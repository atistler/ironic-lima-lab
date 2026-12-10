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
import tempfile


def set_options(text, section, options):
    """Edit active INI options without rewriting comments or unrelated sections."""
    heading = re.search(r'^\[' + re.escape(section) + r'\][ \t]*\n', text, re.M)
    if heading is None:
        text = text.rstrip() + f'\n\n[{section}]\n'
        heading = re.search(r'^\[' + re.escape(section) + r'\][ \t]*\n', text, re.M)
    following = re.search(r'^\[', text[heading.end():], re.M)
    end = heading.end() + following.start() if following else len(text)
    body = text[heading.end():end]
    for key, value in options.items():
        pattern = re.compile(r'^[ \t]*' + re.escape(key) + r'[ \t]*=[^\n]*', re.M)
        replacement = f'{key} = {value}'
        if pattern.search(body):
            body = pattern.sub(replacement, body)
        else:
            body = body.rstrip() + '\n' + replacement + '\n'
    return text[:heading.end()] + body + text[end:]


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


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.stat() if path.exists() else None
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            os.fchmod(handle.fileno(), (previous.st_mode & 0o7777) if previous else 0o644)
            if previous:
                os.fchown(handle.fileno(), previous.st_uid, previous.st_gid)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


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
        write(path, value)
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
