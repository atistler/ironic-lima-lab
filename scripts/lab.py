"""Host lifecycle; all cloud commands execute on guest Linux storage."""
import argparse
import hashlib
import fcntl
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / '.state'
IMAGE = 'https://cloud-images.ubuntu.com/releases/noble/release-20261017/ubuntu-24.04-server-cloudimg-arm64.img'
IMAGE_SHA256 = '50e24e1fb79e89116e939d90aa7738f7af48c442fa1bc2510131e0b39c50348e'


def vm_config(backend, cpus, memory, accelerator, creation_token=None):
    config = {
        'vmType': 'vz', 'arch': 'aarch64',
        'images': [{'location': IMAGE, 'arch': 'aarch64', 'digest': 'sha256:' + IMAGE_SHA256}],
        'cpus': cpus, 'memory': f'{memory}GiB', 'disk': '40GiB',
        'mounts': [], 'containerd': {'system': False, 'user': False},
        'nestedVirtualization': backend == 'vm' and accelerator != 'tcg',
        'ssh': {'localPort': 0, 'loadDotSSHPubKeys': False, 'forwardAgent': False},
        'portForwards': [
            {'guestPort': 80, 'hostPort': 8080 if backend == 'fake' else 8081, 'hostIP': '127.0.0.1'},
            {'guestPortRange': [1, 65535], 'hostIP': '127.0.0.1', 'proto': 'any', 'ignore': True},
        ],
        'provision': [{'mode': 'system', 'script': '''#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git curl jq python3 python3-venv
id stack >/dev/null 2>&1 || useradd -m -d /opt/stack -s /bin/bash stack
printf 'stack ALL=(ALL) NOPASSWD:ALL\\n' > /etc/sudoers.d/ironic-stack
chmod 440 /etc/sudoers.d/ironic-stack
install -d -o stack -g stack /opt/ironic-lab
'''}],
    }

    if creation_token:
        config['provision'][0]['script'] += '\n# ironic-lima-owner:' + creation_token + '\n'
    return config


def check_existing(saved, requested):
    differences = [k for k in ('backend', 'cpus', 'memory', 'accelerator', 'node_memory', 'node_count', 'deploy_timeout')
                   if saved.get(k) != requested.get(k)]
    if differences:
        raise ValueError('Existing VM settings differ: ' + ', '.join(differences)
                         + '. Reuse its saved settings; resizing is a separate explicit operation.')


def instance_identity(instance, *, directory_only=False):
    """VZ machine identity survives reboot and changes when a VM is recreated."""
    directory = Path(instance['dir']).resolve(strict=True)
    if directory_only:
        stat = directory.stat()
        return {'directory': str(directory), 'device': stat.st_dev, 'inode': stat.st_ino,
                'created_ns': int(stat.st_birthtime * 10**9) if hasattr(stat, 'st_birthtime') else None}
    identifier = directory / 'vz-identifier'
    return {'directory': str(directory),
            'vz_id_sha256': hashlib.sha256(identifier.read_bytes()).hexdigest()}


def verify_owner(saved, instance):
    if not saved or not saved.get('ownership'):
        raise ValueError('Instance ownership is unverified. Review doctor output and explicitly migrate legacy state.')
    if saved['ownership'] != instance_identity(instance, directory_only='inode' in saved['ownership']):
        raise ValueError('Lima instance identity changed; refusing to access or stop a replacement VM.')


def migrate_legacy(saved, instance, fingerprint):
    if not saved or 'schema' in saved or 'ownership' in saved:
        raise ValueError('Migration requires a legacy settings record; pending or owned records cannot adopt an instance.')
    identity = instance_identity(instance)
    if fingerprint != identity['vz_id_sha256']:
        raise ValueError('Expected instance fingerprint does not match the inspected Lima VZ identity.')
    config = instance.get('config', {})
    expected_port = 8080 if saved['backend'] == 'fake' else 8081
    image_matches = any(image.get('digest') == 'sha256:' + IMAGE_SHA256
                        for image in config.get('images', []))
    port_matches = any(port.get('guestPort') == 80 and port.get('hostPort') == expected_port
                       and port.get('hostIP') == '127.0.0.1' for port in config.get('portForwards', []))
    if not (instance.get('name') == 'ironic-' + saved['backend']
            and instance.get('vmType') == 'vz' and instance.get('arch') == 'aarch64'
            and instance.get('cpus') == saved['cpus']
            and instance.get('memory') == saved['memory'] * 2**30
            and image_matches and port_matches):
        raise ValueError('Legacy Lima configuration does not match this lab settings and pinned image.')
    return dict(saved, schema=2, ownership=identity, node_count=saved.get('node_count', 2),
                deploy_timeout=saved.get('deploy_timeout', 7200 if saved['accelerator'] == 'tcg' else 2400))


def recover_creation(saved, instance):
    token = saved.get('creation_token')
    if saved.get('ownership') or not token:
        raise ValueError('Recovery requires a pending creation record with its original ownership token.')
    marker = '# ironic-lima-owner:' + token
    scripts = [entry.get('script', '') for entry in instance.get('config', {}).get('provision', [])]
    if not any(marker in script.splitlines() for script in scripts):
        raise ValueError('Pending creation token does not match this Lima instance; refusing recovery.')
    return dict(saved, ownership=instance_identity(instance, directory_only=True))


def cloud_environment(saved):
    return {'LAB_NODE_COUNT': str(saved.get('node_count', 2)),
            'LAB_ACCELERATOR': saved['accelerator'],
            'LAB_DEPLOY_TIMEOUT': str(saved.get('deploy_timeout', 7200 if saved['accelerator'] == 'tcg' else 2400))}


def write_record(path, saved):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(saved, indent=2) + '\n')
    temporary.replace(path)


def parse_instances(output):
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def run(*args, capture=False, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, text=True,
                          stdout=subprocess.PIPE if capture else None, **kwargs)


def instances():
    return parse_instances(run('limactl', 'list', '--json', capture=True).stdout)


def guest(name, *args, **kwargs):
    return run('limactl', 'shell', name, '--', *args, **kwargs)


def sync_guest(name):
    guest(name, 'sudo', 'install', '-d', '-o', 'stack', '-g', 'stack', '/opt/ironic-lab')
    with tempfile.TemporaryFile() as archive:
        with tarfile.open(fileobj=archive, mode='w') as out:
            for source in sorted((ROOT / 'guest').glob('*')):
                if source.is_file():
                    out.add(source, arcname=source.name)
        archive.seek(0)
        subprocess.run(['limactl', 'shell', name, '--', 'sudo', 'tar', '--no-same-owner',
                        '-xf', '-', '-C', '/opt/ironic-lab'], stdin=archive, check=True)
    guest(name, 'sudo', 'chown', '-R', 'stack:stack', '/opt/ironic-lab')


def cloud(name, args):
    guest(name, 'sudo', '-u', 'stack', '-H', 'bash', '-lc',
          'cd /opt/stack; . /opt/ironic-lab/cloud.sh; exec ' + shlex.join(
              ['env', *(key + '=' + value for key, value in cloud_environment(
                  json.loads((STATE / name.removeprefix('ironic-') / 'settings.json').read_text())).items()), *args]))


def preflight(current, requested, name, *, allow_memory_overcommit=False):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise ValueError('This profile requires an Apple Silicon Mac with Lima VZ.')
    total = int(run('sysctl', '-n', 'hw.memsize', capture=True).stdout) / 2**30
    other = [v for v in current if v['name'] != name and v['status'] == 'Running']
    for vm in other:
        print(f"Other running VM: {vm['name']} ({vm['memory'] / 2**30:g} GiB); leaving it unchanged.", flush=True)
    committed = sum(v['memory'] / 2**30 for v in other)
    memory_warnings = []
    if requested['memory'] + committed > total - 2:
        memory_warnings.append(f"Requested {requested['memory']} GiB plus {committed:g} GiB in other VMs "
                               f"leaves less than 2 GiB of {total:g} GiB for macOS.")
    if requested['memory'] < (6 if requested['backend'] == 'fake' else 6 + requested.get('node_count', 2) * requested['node_memory'] / 1024):
        memory_warnings.append('Memory budget is below 6 GiB for services plus all configured backing nodes running together.')
    if memory_warnings and not allow_memory_overcommit:
        raise ValueError(' '.join(memory_warnings) + ' Stop an unneeded VM, or explicitly use --allow-memory-overcommit for a reduced-memory trial.')
    for warning in memory_warnings:
        print('lab: Memory overcommit allowed: ' + warning, file=sys.stderr, flush=True)
    if requested['backend'] == 'vm' and requested['accelerator'] == 'auto':
        brand = run('sysctl', '-n', 'machdep.cpu.brand_string', capture=True).stdout.strip()
        if 'Apple M1' in brand or 'Apple M2' in brand or int(platform.mac_ver()[0].split('.')[0]) < 15:
            raise ValueError('Nested KVM requires M3+ and macOS 15+. Use --accelerator tcg explicitly (slow).')
    free = shutil.disk_usage(Path.home()).free / 2**30
    existing = any(vm['name'] == name for vm in current)
    minimum_free = 5 if existing else 20
    if free < minimum_free:
        purpose = 'resuming the existing lab' if existing else 'installation and volume storage'
        raise ValueError(f'Only {free:.1f} GiB free on the host; need at least {minimum_free} GiB for {purpose}.')


def parser():
    p = argparse.ArgumentParser(description='DevStack / Ironic / Placement on Lima')
    p.add_argument('command', choices=['up', 'down', 'status', 'shell', 'openstack', 'seed',
                                      'candidates', 'verify', 'services', 'boot-check', 'logs', 'credentials', 'doctor', 'migrate-state', 'recover-create'])
    p.add_argument('--backend', choices=['fake', 'vm'], default='fake')
    p.add_argument('--cpus', type=int)
    p.add_argument('--memory', type=int, help='outer VM RAM, GiB')
    p.add_argument('--allow-memory-overcommit', action='store_true',
                   help='allow up below the 2 GiB macOS reserve or the all-nodes RAM budget; may swap or time out')
    p.add_argument('--node-memory', type=int, help='each backing node RAM, MiB (initially 4096)')
    p.add_argument('--accelerator', choices=['auto', 'tcg'])
    p.add_argument('--node-count', type=int, help='VM backing nodes (at least two, default two)')
    p.add_argument('--deploy-timeout', type=int, help='bounded deployment deadline in seconds (KVM 2400, TCG 7200)')
    p.add_argument('--instance-id', help='reviewed VZ fingerprint, only for explicit legacy state migration')
    return p


def _main(argv=None):
    p = parser()
    # Keep everything following -- byte-for-byte as subprocess arguments.
    raw = list(sys.argv[1:] if argv is None else argv)
    cut = raw.index('--') if '--' in raw else len(raw)
    options, extra = p.parse_known_args(raw[:cut])
    extra += raw[cut + 1:]
    if extra and options.command not in ('shell', 'openstack', 'candidates', 'verify', 'boot-check'):
        p.error('Unexpected arguments: ' + shlex.join(extra))
    if not shutil.which('limactl'):
        p.error('Install Lima first: brew install lima')
    name = 'ironic-' + options.backend
    folder = STATE / options.backend
    record = folder / 'settings.json'
    try:
        current = instances()
        found = next((v for v in current if v['name'] == name), None)
        saved = json.loads(record.read_text()) if record.exists() else {}
        if options.command in ('doctor', 'status'):
            print(json.dumps(found or {'name': name, 'status': 'Not created'}, indent=2))
            if options.command == 'doctor':
                if found:
                    print(json.dumps({'identity': instance_identity(found, directory_only=not (Path(found['dir']) / 'vz-identifier').exists())}, indent=2))
                print(run('limactl', '--version', capture=True).stdout.strip())
                if found and found['status'] == 'Running' and saved.get('ownership'):
                    verify_owner(saved, found)
                    guest(name, 'bash', '-lc', 'free -h; df -h /; test ! -e /dev/kvm || ls -l /dev/kvm')
            return
        if options.command == 'recover-create':
            if not found:
                raise ValueError('No instance exists for pending creation recovery; run up to retry creation.')
            write_record(record, recover_creation(saved, found))
            print('Recovered ownership from original creation token; VM unchanged.')
            return
        if options.command == 'migrate-state':
            if not found or not options.instance_id:
                raise ValueError('Migration requires an existing instance and --instance-id from reviewed doctor output.')
            write_record(record, migrate_legacy(saved, found, options.instance_id))
            print('Recorded reviewed legacy instance identity; VM unchanged.')
            return
        if found:
            verify_owner(saved, found)
        if options.command == 'up':
            requested = {'backend': options.backend, 'cpus': options.cpus if options.cpus is not None else saved.get('cpus', 4),
                         'memory': options.memory if options.memory is not None else saved.get('memory', 8 if options.backend == 'fake' else 16),
                         'accelerator': options.accelerator or saved.get('accelerator', 'auto'),
                         'node_memory': options.node_memory if options.node_memory is not None else saved.get('node_memory', 4096),
                         'node_count': options.node_count if options.node_count is not None else saved.get('node_count', 2),
                         'deploy_timeout': options.deploy_timeout if options.deploy_timeout is not None else saved.get('deploy_timeout', 7200 if (options.accelerator or saved.get('accelerator')) == 'tcg' else 2400)}
            if any(requested[k] <= 0 for k in ('cpus', 'memory', 'node_memory', 'deploy_timeout')):
                raise ValueError('CPU, RAM and deployment deadline values must be positive.')
            if requested['node_count'] < 2:
                raise ValueError('At least two backing nodes are required for A100 and H100 trait profiles.')
            if options.backend == 'fake' and options.node_count is not None:
                raise ValueError('--node-count applies only to the VM backend; fake mode has eight fixed nodes.')
            if saved:
                check_existing(saved, requested)
            if found and not saved:
                raise ValueError(f'{name} already exists without this workspace settings; refusing to adopt it.')
            if found is None or found['status'] != 'Running':
                preflight(current, requested, name, allow_memory_overcommit=options.allow_memory_overcommit)
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(STATE, 0o700)
            if found is None:
                config = folder / 'lima.json'
                token = str(uuid.uuid4())
                config.write_text(json.dumps(vm_config(options.backend, requested['cpus'], requested['memory'],
                                                       requested['accelerator'], token), indent=2))
                # Pending settings never authorize an existing instance. Bind identity
                # after create succeeds and before starting or writing into the guest.
                saved = dict(requested, schema=2, creation_token=token)
                write_record(record, saved)
                run('limactl', 'create', '--tty=false', '--name=' + name, config)
                created = next(v for v in instances() if v['name'] == name)
                saved = recover_creation(saved, created)
                write_record(record, saved)
                run('limactl', 'start', '--tty=false', name)
            elif found['status'] != 'Running':
                run('limactl', 'start', '--tty=false', name)
            sync_guest(name)
            if options.backend == 'vm' and requested['accelerator'] == 'auto':
                guest(name, 'sudo', 'test', '-r', '/dev/kvm')
            guest(name, 'sudo', 'env', 'LAB_BACKEND=' + options.backend,
                  'LAB_ACCELERATOR=' + requested['accelerator'], 'LAB_NODE_MEMORY=' + str(requested['node_memory']),
                  'LAB_NODE_COUNT=' + str(requested['node_count']), 'LAB_DEPLOY_TIMEOUT=' + str(requested['deploy_timeout']),
                  'bash', '/opt/ironic-lab/bootstrap.sh', options.backend)
            cloud(name, ['python3', '/opt/ironic-lab/lab-openstack.py', '--backend', options.backend, 'seed'])
            print(f'Horizon: http://127.0.0.1:{8080 if options.backend == "fake" else 8081}/dashboard')
            print(f'Credentials: ./lab credentials --backend {options.backend}')
        elif options.command == 'down':
            if found and found['status'] == 'Running':
                run('limactl', 'stop', name)
            else:
                print(f'{name} is already stopped or absent; disks retained.')
        else:
            if not found or found['status'] != 'Running':
                raise ValueError(f'{name} is not running. Run ./lab up --backend {options.backend}')
            if options.command == 'shell':
                guest(name, *(extra or ['sudo', '-iu', 'stack']))
            elif options.command == 'openstack':
                cloud(name, ['openstack', *extra])
            elif options.command in ('seed', 'candidates', 'verify', 'services'):
                sync_guest(name)
                cloud(name, ['python3', '/opt/ironic-lab/lab-openstack.py', '--backend', options.backend,
                             options.command, *extra])
                if options.command == 'services':
                    cloud(name, ['python3', '/opt/ironic-lab/acceptance.py', '--backend', options.backend, 'all'])
            elif options.command == 'boot-check':
                if options.backend != 'vm':
                    raise ValueError('boot-check requires --backend vm; fake nodes have no operating system.')
                sync_guest(name)
                cloud(name, ['python3', '/opt/ironic-lab/acceptance.py', '--backend', 'vm', 'vm-boot', *extra])
            elif options.command == 'logs':
                guest(name, 'sudo', 'bash', '-lc', 'tail -n 100 /opt/stack/lab-state/bootstrap.log; systemctl --failed --no-pager')
            elif options.command == 'credentials':
                guest(name, 'sudo', 'cat', '/opt/stack/lab-state/credentials')
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f'lab: {exc}', file=sys.stderr)
        sys.exit(1)


def main(argv=None):
    # Serialize snapshots and state writes so concurrent up cannot replace the
    # creation token recorded by the process that successfully created the VM.
    raw = list(sys.argv[1:] if argv is None else argv)
    options, _ = parser().parse_known_args(raw[:raw.index('--')] if '--' in raw else raw)
    if options.command not in ('up', 'down', 'migrate-state', 'recover-create'):
        return _main(argv)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / (options.backend + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('lab: Another command is using this backend; retry after it finishes.', file=sys.stderr)
            raise SystemExit(1)
        return _main(argv)
