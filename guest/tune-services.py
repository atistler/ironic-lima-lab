#!/usr/bin/env python3
"""Apply the lab's small service profile to an idle, installed DevStack guest.

Keeps every service. MySQL Performance Schema SQL diagnostics are disabled;
ordinary database/API operations remain enabled. No process memory cap is set.
"""
import json
import os
from pathlib import Path
import re
import subprocess


if __package__:
    from .config_files import atomic_write, set_options
else:
    from config_files import atomic_write, set_options


def plan(root=Path('/')):
    changes = {}
    def ini(name, section, options):
        path = root / name
        if path.exists():
            changes[path] = set_options(path.read_text(), section, options)
    ini('etc/neutron/neutron.conf', 'DEFAULT', {'rpc_state_report_workers': '0'})
    # DevStack appends [mysqld] values after !includedir; edit those actual
    # active values rather than add an earlier include that they would override.
    ini('etc/mysql/my.cnf', 'mysqld', {
        'performance_schema': 'OFF', 'max_connections': '256',
        'table_open_cache': '512', 'key_buffer_size': '1M',
    })
    changes[root / 'etc/systemd/system/devstack@.service.d/lab-memory.conf'] = (
        '[Service]\nEnvironment="MALLOC_ARENA_MAX=2"\n')
    unit = root / 'etc/systemd/system/devstack@redfish-emulator.service'
    if unit.exists():
        original = unit.read_text()
        changed = re.sub(r'(?<=--workers )2(?= )', '1', original)
        if changed == original and '--workers 1 ' not in original:
            raise RuntimeError('Redfish service command changed; review its worker setting')
        changes[unit] = changed
    return {path: value for path, value in changes.items()
            if not path.exists() or path.read_text() != value}


def command(*args):
    # Neutron's graceful shutdown can use its full five-minute systemd stop
    # deadline; allow that job to finish before declaring restart failure.
    return subprocess.check_output(args, text=True, timeout=600)


def main():
    if os.geteuid() != 0 or not Path('/opt/stack/lab-state/installed').exists():
        raise RuntimeError('Run as root inside an installed lab guest')
    pending = Path('/opt/stack/lab-state/service-tuning-restart-pending')
    changes = plan()
    if not changes and not pending.exists():
        print('Small service profile unchanged')
        return
    servers = json.loads(command('sudo', '-u', 'stack', '-H', 'bash', '-lc',
        'cd /opt/stack; . /opt/ironic-lab/cloud.sh; openstack server list --all-projects -f json'))
    if servers:
        print('Small service profile deferred: delete existing Nova servers before applying')
        return
    if Path('/opt/stack/lab-state/backend').read_text().strip() == 'vm':
        if command('virsh', '-c', 'qemu:///system', 'list', '--name').strip():
            print('Small service profile deferred: backing VM is running')
            return
    backup = Path('/opt/stack/lab-state/service-tuning-originals')
    backup.mkdir(mode=0o700, exist_ok=True)
    pending.touch(mode=0o600)
    for path, value in changes.items():
        saved = backup / str(path).lstrip('/')
        if path.exists() and not saved.exists():
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text(path.read_text())
            saved.chmod(0o600)
        atomic_write(path, value)
    command('systemctl', 'daemon-reload')
    # MySQL connections recover during the subsequent restart of all services.
    command('systemctl', 'restart', 'mysql.service')
    units = command('systemctl', 'list-unit-files', 'devstack@*.service',
                    '--no-legend', '--no-pager')
    names = [line.split()[0] for line in units.splitlines() if line.strip()]
    if not names:
        raise RuntimeError('No DevStack services found; restart marker retained')
    command('systemctl', 'restart', *names)
    pending.unlink()
    print('Small service profile applied; all DevStack services retained and restarted')


if __name__ == '__main__':
    main()
