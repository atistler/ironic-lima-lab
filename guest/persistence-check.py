#!/usr/bin/env python3
"""Preserve owned Nova/Ironic, Glance and Cinder resources over an outer reboot.

Run as stack with cloud.sh sourced. Commands (same backend and record each time):
  python3 /opt/ironic-lab/persistence-check.py --backend vm prepare
  # Stop/start Lima from the host; run ./lab up --backend vm to resume services.
  python3 /opt/ironic-lab/persistence-check.py --backend vm check
  python3 /opt/ironic-lab/persistence-check.py --backend vm cleanup

Use --backend fake for control-plane persistence without real guest login. VM mode
writes a marker on the deployed guest disk and proves it after reboot. If Nova
reports SHUTOFF, check explicitly starts that existing server and records the
transition. It never rebuilds/replaces a server. A failed prepare retains its
private record/key so cleanup can remove only its exact resources. Do not delete
the record until cleanup succeeds. No credentials or private keys are printed.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import uuid


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def save(path, record, *, create=False):
    descriptor, temporary = tempfile.mkstemp(prefix='.persistence-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(record, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def association(cloud, record):
    node = cloud.node(record['node'])
    if node.get('instance_uuid') != record['server']:
        raise AssertionError('original Ironic node no longer belongs to the recorded Nova server')
    allocations = cloud.placement('/allocations/' + record['server'])['allocations']
    actual = {provider: value['resources'] for provider, value in allocations.items()}
    if actual != {record['node']: {'CUSTOM_BAREMETAL': 1}}:
        raise AssertionError(f'original whole-node allocation changed: {actual}')
    return node


def guest_marker(cloud, mod, acceptance, record, directory, write=False, before_probe=None):
    routers = acceptance.neutron(cloud, directory)
    server = cloud.osc('server', 'show', record['server'])
    addresses = acceptance.server_addresses(server.get('addresses', {}), os.getenv('LAB_NETWORK', 'private'))
    if not addresses:
        raise AssertionError('recorded server has no private IPv4 address')
    target = '/home/' + os.getenv('LAB_GUEST_USER', 'cirros') + '/lab-persistence-' + record['token']
    command = 'cat ' + shlex.quote(target)
    if write:
        command = 'umask 077; printf %s ' + shlex.quote(record['token']) + ' > ' + shlex.quote(target) + '; sync; ' + command
    def probe():
        if before_probe is not None and not before_probe():
            return None
        for namespace in [*routers, None]:
            for address in addresses:
                result = acceptance.ssh_probe(namespace, address, Path(record['key_path']), command)
                if result.returncode == 0 and result.stdout.strip() == record['token']:
                    return {'namespace': namespace, 'address': address, 'persistent_file': target}
        return None
    return mod.poll(probe, bool, timeout=int(os.getenv('LAB_SSH_TIMEOUT', '600')), interval=10)


def prepare(cloud, mod, acceptance, path):
    if path.exists():
        raise RuntimeError('persistence record already exists; check or cleanup it first')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = uuid.uuid4().hex
    name = 'lab-persist-' + token
    record = {'backend': cloud.backend, 'token': token, 'name': name,
              'profile': 'a100' if cloud.backend == 'vm' else 'cpu', 'phase': 'preparing'}
    save(path, record, create=True)
    # Record exact names before requests so cleanup can recover a lost response.
    if cloud.backend == 'vm':
        key_directory = path.parent / (name + '-keys')
        key_directory.mkdir(mode=0o700)
        record.update(keypair_name=name, key_directory=str(key_directory),
                      key_path=str(key_directory / 'id_rsa'))
        save(path, record)
        acceptance.execute(['ssh-keygen', '-q', '-t', 'rsa', '-b', '2048', '-N', '', '-f', record['key_path']])
        cloud.osc('keypair', 'create', name, '--public-key', record['key_path'] + '.pub')
        record['keypair_created'] = True
        save(path, record)
    with tempfile.TemporaryDirectory() as temporary:
        image = Path(temporary) / 'persistence.raw'
        image.write_bytes(uuid.uuid4().bytes * 256)
        record.update(image_name=name, checksum=hashlib.sha256(image.read_bytes()).hexdigest())
        save(path, record)
        record['image'] = cloud.osc('image', 'create', name, '--disk-format', 'raw', '--container-format', 'bare', '--file', image)['id']
        save(path, record)
    record['volume_name'] = name
    save(path, record)
    record['volume'] = cloud.osc('volume', 'create', name, '--size', '1')['id']
    save(path, record)
    volume = mod.poll(lambda: cloud.osc('volume', 'show', record['volume']),
                      lambda item: item['status'] in ('available', 'error'), timeout=180)
    if volume['status'] != 'available':
        raise AssertionError('persistence volume did not become available')
    cloud.wait_candidates(record['profile'])
    record['server_name'] = name
    save(path, record)
    extra = ['--key-name', name] if cloud.backend == 'vm' else []
    record['server'] = cloud.create(record['profile'], name, extra=extra)
    save(path, record)
    record['node'] = cloud.assert_active(record['server'], record['profile'])
    save(path, record)
    if cloud.backend == 'vm':
        record['login_before'] = guest_marker(cloud, mod, acceptance, record, path.parent, write=True)
    record['phase'] = 'prepared'
    save(path, record)
    print(f'Persistence resources prepared; private record: {path}. Reboot/resume the outer Lima VM, then run check.')


def resume_probe(cloud, path, record):
    """Reconcile fresh control-plane state during the bounded SSH poll."""
    start_requested = False
    def ready():
        nonlocal start_requested
        node = association(cloud, record)
        server = cloud.osc('server', 'show', record['server'])
        status = server['status']
        record.setdefault('status_after_resume', status)
        record['latest_resume_status'] = status
        save(path, record)
        if status == 'ERROR':
            raise AssertionError('recorded Nova server entered ERROR during resume')
        if status == 'SHUTOFF' and not start_requested:
            print('Recorded server survived as SHUTOFF; explicitly starting that same Nova server.', flush=True)
            start_requested = True
            record['explicit_start_after_resume'] = True
            save(path, record)
            cloud.osc('server', 'start', record['server'], output=False)
        return status == 'ACTIVE' and (cloud.backend == 'fake' or node.get('power_state') != 'power off')
    return ready


def check(cloud, mod, acceptance, path, record):
    if record.get('phase') not in ('prepared', 'checked'):
        raise RuntimeError('prepare did not complete; inspect the record and cleanup partial resources')
    association(cloud, record)
    reconcile = resume_probe(cloud, path, record)
    reconcile()
    if cloud.backend == 'fake':
        # FakeDeploy may report power off after activation. Nova's status is
        # the simulated server liveness check; fake nodes have no SSH guest.
        mod.poll(reconcile, bool, timeout=cloud.timeout)
    if cloud.osc('volume', 'show', record['volume'])['status'] != 'available':
        raise AssertionError('original Cinder volume is not available')
    with tempfile.TemporaryDirectory() as temporary:
        image = Path(temporary) / 'persistence.raw'
        cloud.osc('image', 'save', record['image'], '--file', image, output=False)
        if hashlib.sha256(image.read_bytes()).hexdigest() != record['checksum']:
            raise AssertionError('original Glance image content changed')
    if cloud.backend == 'vm':
        record['login_after'] = guest_marker(cloud, mod, acceptance, record, path.parent,
                                             before_probe=reconcile)
    selected = cloud.assert_active(record['server'], record['profile'])
    if selected != record['node']:
        raise AssertionError('Nova server changed Ironic nodes across reboot')
    association(cloud, record)
    record['phase'] = 'checked'
    save(path, record)
    print('Persistent Nova/Ironic association, whole-node allocation, Glance checksum and Cinder volume passed.'
          + (' SSH login and the original guest disk marker also passed.' if cloud.backend == 'vm' else ''))


def resolve_owned(cloud, record, kind):
    identifier = record.get(kind)
    name = record.get(kind + '_name')
    if not identifier and not name:
        return None
    values = cloud.osc(kind, 'list')
    matches = [item for item in values if (item.get('ID') == identifier if identifier else item.get('Name') == name)]
    if len(matches) > 1:
        raise RuntimeError(f'ambiguous owned {kind}; refusing cleanup')
    return matches[0]['ID'] if matches else None


def cleanup(cloud, mod, path, record):
    # Persist each completed deletion, allowing retry after a partial failure.
    server = resolve_owned(cloud, record, 'server')
    original_server = server or record.get('server')
    node = record.get('node')
    if server:
        if not record.get('server'):
            record['server'] = server
            save(path, record)
        try:
            if not node:
                associated = next((item for item in cloud.node_list() if item.get('instance_uuid') == server), None)
                if associated:
                    node = record['node'] = associated['uuid']
                    save(path, record)
        finally:
            cloud.osc('server', 'delete', server, '--wait', output=False)
    if original_server:
        mod.poll(lambda: cloud.placement('/allocations/' + original_server)['allocations'], lambda value: not value, timeout=180)
    if node:
        mod.poll(lambda: cloud.node(node),
                 lambda value: value['provision_state'] == 'available' and not value.get('instance_uuid'), timeout=cloud.timeout)
    record.pop('server', None)
    record.pop('server_name', None)
    record.pop('node', None)
    save(path, record)
    volume = resolve_owned(cloud, record, 'volume')
    if volume:
        cloud.delete_volume(volume)
    record.pop('volume', None)
    record.pop('volume_name', None)
    save(path, record)
    image = resolve_owned(cloud, record, 'image')
    if image:
        cloud.osc('image', 'delete', image, output=False)
    record.pop('image', None)
    record.pop('image_name', None)
    save(path, record)
    if record.get('keypair_name'):
        keys = cloud.osc('keypair', 'list')
        if any(item['Name'] == record['keypair_name'] for item in keys):
            cloud.osc('keypair', 'delete', record['keypair_name'], output=False)
        # Older records named a key beside the record before ssh-keygen ran.
        # Only a completed keypair creation proves that their files were ours.
        key_path = Path(record['key_path'])
        key_directory = record.get('key_directory')
        if key_directory:
            expected = path.parent / ('lab-persist-' + record['token'] + '-keys')
            if Path(key_directory) != expected or key_path != expected / 'id_rsa':
                raise RuntimeError('unexpected persistence key location; refusing to unlink')
        if key_directory or (record.get('keypair_created') and key_path == path.with_suffix('.key')):
            key_path.unlink(missing_ok=True)
            Path(str(key_path) + '.pub').unlink(missing_ok=True)
            if key_directory and Path(key_directory).exists():
                Path(key_directory).rmdir()
    path.unlink()
    print('Only recorded persistence resources cleaned up.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--backend', choices=('fake', 'vm'), required=True)
    parser.add_argument('--record', type=Path, default=Path('/opt/stack/lab-state/persistence-check.json'))
    parser.add_argument('command', choices=('prepare', 'check', 'cleanup'))
    args = parser.parse_args()
    args.record = args.record.resolve()
    parent = Path(__file__).resolve().parent
    mod = load('persistence_cloud', parent / 'lab-openstack.py')
    acceptance = load('persistence_acceptance', parent / 'acceptance.py')
    cloud = mod.Cloud(args.backend)
    if args.command == 'prepare':
        prepare(cloud, mod, acceptance, args.record)
        return
    record = json.loads(args.record.read_text())
    if record['backend'] != args.backend:
        raise RuntimeError('record backend differs; refusing resources from another backend')
    if args.command == 'check':
        check(cloud, mod, acceptance, args.record, record)
    else:
        cleanup(cloud, mod, args.record, record)


if __name__ == '__main__':
    main()
