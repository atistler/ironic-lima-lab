#!/usr/bin/env python3
"""Small operator and acceptance-test client. No SDK or host credentials needed."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import urllib.parse
import uuid

PROFILES = {
    'cpu': [],
    'a100': ['CUSTOM_GPU_A100', 'CUSTOM_GPU_COUNT_4'],
    'h100': ['CUSTOM_GPU_H100', 'CUSTOM_GPU_COUNT_8'],
    'mi350p': ['CUSTOM_GPU_AMD_MI350P'],
    'impossible': ['CUSTOM_GPU_A100', 'CUSTOM_GPU_COUNT_8'],
}
GPU_PROFILES = ('a100', 'h100', 'mi350p')
LAB_TRAITS = frozenset(trait for traits in PROFILES.values() for trait in traits)


def nodes(backend):
    if backend == 'fake':
        profiles = ['cpu', 'cpu', 'a100', 'a100', 'h100', 'h100', 'mi350p', 'mi350p']
    else:
        count = int(os.getenv('LAB_NODE_COUNT', '2'))
        if count < 2:
            raise ValueError('LAB_NODE_COUNT must be at least 2')
        profiles = [GPU_PROFILES[index % len(GPU_PROFILES)] for index in range(count)]
    return [(f'lima-{backend}-{index + 1}', profile) for index, profile in enumerate(profiles)]


def gpu_profiles(backend):
    """GPU profiles present in this backend's configured node layout."""
    return tuple(dict.fromkeys(profile for _, profile in nodes(backend) if profile in GPU_PROFILES))


def flavor_properties(profile):
    result = {'resources:CUSTOM_BAREMETAL': '1'}
    result.update({'resources:' + key: '0' for key in ['VCPU', 'MEMORY_MB', 'DISK_GB']})
    result.update({'trait:' + trait: 'required' for trait in PROFILES[profile]})
    return result


def flavor_matches(properties, profile):
    if not isinstance(properties, dict):
        return False
    scheduling = {key: str(value) for key, value in properties.items()
                  if key.startswith(('resources:', 'trait:'))}
    return scheduling == flavor_properties(profile)


def ensure_reseedable(node):
    if node['provision_state'] not in ('available', 'enroll', 'manageable') or node.get('instance_uuid'):
        raise RuntimeError(f"refusing to modify node {node['uuid']} in {node['provision_state']} with instance {node.get('instance_uuid')}")


def seed_action(node, name, profile):
    gpu_traits = set(node.get('traits', [])) & LAB_TRAITS
    matches = (node.get('name') == name and node.get('resource_class') == 'baremetal'
               and gpu_traits == set(PROFILES[profile]) and node.get('automated_clean') is False)
    if matches and node['provision_state'] in ('active', 'available'):
        return 'skip'
    ensure_reseedable(node)
    return 'mutate'


def trait_commands(identifier, profile, current=()):
    desired = set(PROFILES[profile])
    managed = set(current) & LAB_TRAITS
    commands = []
    if managed - desired:
        commands.append(['baremetal', 'node', 'trait', 'remove', identifier, *sorted(managed - desired)])
    if desired - managed:
        commands.append(['baremetal', 'node', 'trait', 'add', identifier, *sorted(desired - managed)])
    return commands


def poll(observe, accept, timeout=180, interval=3):
    deadline = time.monotonic() + timeout
    while True:
        value = observe()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f'timed out; last observation: {value}')
        time.sleep(min(interval, max(0, deadline - time.monotonic())))


class SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Keep authenticated requests on the service's original origin."""
    def redirect_request(self, request, fp, code, message, headers, newurl):
        def origin(url):
            parts = urllib.parse.urlsplit(url)
            port = parts.port if parts.port is not None else {'http': 80, 'https': 443}.get(parts.scheme)
            return parts.scheme, parts.hostname, port

        if origin(request.full_url) != origin(newurl):
            raise ValueError('Refusing cross-origin service redirect')
        return super().redirect_request(request, fp, code, message, headers, newurl)


class Cloud:
    def __init__(self, backend):
        self.backend = backend
        self.cloud = os.getenv('OS_CLOUD', 'devstack-admin')
        self.ironic_cloud = os.getenv('IRONIC_CLOUD', 'devstack-system-admin')
        default_timeout = 300
        if backend == 'vm':
            default_timeout = 7200 if os.getenv('LAB_ACCELERATOR') == 'tcg' else 2400
        self.timeout = int(os.getenv('LAB_DEPLOY_TIMEOUT', default_timeout))
        self._placement = None

    def osc(self, *args, ironic=False, output=True, timeout=240):
        cloud = self.ironic_cloud if ironic else self.cloud
        command = ['openstack', '--os-cloud', cloud, '--os-baremetal-api-version', '1.82', *map(str, args)]
        if output:
            command += ['-f', 'json']
        result = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(f"openstack {' '.join(map(str, args))}: {result.stderr.strip()}")
        return json.loads(result.stdout) if output else result.stdout

    def placement(self, path):
        for attempt in range(2):
            try:
                return self._placement_request(path)
            except urllib.error.HTTPError as error:
                if error.code != 401 or attempt == 1:
                    raise
                # Long provisioning runs can outlive the Keystone token.
                # Clear the endpoint with the token and retry authentication once.
                self._placement = None

    def _placement_request(self, path):
        if self._placement is None:
            token = self.osc('token', 'issue')['id']
            endpoints = self.osc('endpoint', 'list', '--service', 'placement', '--interface', 'public')
            if len(endpoints) != 1:
                raise RuntimeError(f'expected one Placement endpoint, found {endpoints}')
            self._placement = (endpoints[0]['URL'].rstrip('/'), token)
        endpoint, token = self._placement
        request = urllib.request.Request(endpoint + path, headers={
            'X-Auth-Token': token, 'OpenStack-API-Version': 'placement 1.39'})
        opener = urllib.request.build_opener(SameOriginRedirects())
        with opener.open(request, timeout=30) as response:
            return json.load(response)

    def node_list(self):
        values = self.osc('baremetal', 'node', 'list', '--long', ironic=True)
        aliases = {'UUID': 'uuid', 'Name': 'name', 'Instance UUID': 'instance_uuid',
                   'Provisioning State': 'provision_state', 'Resource Class': 'resource_class'}
        return [{aliases.get(key, key): value for key, value in item.items()} for item in values]

    def node(self, identifier):
        return self.osc('baremetal', 'node', 'show', identifier, ironic=True)

    def ensure_fake_port(self, identifier, index):
        ensure_reseedable(self.node(identifier))
        address = f'52:54:00:fa:00:{index + 1:02x}'
        ports = self.osc('baremetal', 'port', 'list', '--address', address,
                         '--fields', 'uuid', 'address', 'node_uuid', ironic=True)
        if ports:
            if len(ports) != 1 or ports[0]['node_uuid'] != identifier:
                raise RuntimeError(f'expected MAC {address} belongs to another node; refusing to modify its port')
            return
        self.osc('baremetal', 'port', 'create', '--node', identifier, address, ironic=True)

    def ensure_fake_power_off(self, identifier):
        node = self.node(identifier)
        ensure_reseedable(node)
        if node.get('power_state') != 'power off':
            # FakePower otherwise preserves its initial null state forever.
            # Nova reserves the entire provider when power state is unknown.
            self.osc('baremetal', 'node', 'power', 'off', identifier, output=False, ironic=True)
        poll(lambda: self.node(identifier),
             lambda value: value.get('power_state') == 'power off'
             and not value.get('target_power_state'), timeout=180)

    def seed(self):
        desired = nodes(self.backend)
        existing = self.node_list()
        # VM domains and Redfish connection details belong to upstream DevStack.
        if self.backend == 'vm':
            existing = sorted(existing, key=lambda node: node['uuid'])
            if len(existing) != len(desired):
                raise RuntimeError(f'expected {len(desired)} DevStack backing nodes, found {len(existing)}')
            selected = existing
        else:
            selected = [next((node for node in existing if node.get('name') == name), None) for name, _ in desired]
        # Preflight all nodes before any mutation; never reassign an active VM.
        actions = []
        for (name, profile), node in zip(desired, selected):
            if node:
                current = self.node(node['uuid'])
                actions.append('held' if self.foreign_maintenance(current) else seed_action(current, name, profile))
            else:
                actions.append('mutate')
        for index, ((name, profile), node) in enumerate(zip(desired, selected)):
            if actions[index] == 'held':
                print(f'{name}: {node["uuid"]} in operator maintenance; skipping', flush=True)
                continue
            if actions[index] == 'skip':
                if self.backend == 'fake' and self.node(node['uuid'])['provision_state'] == 'available':
                    with self.seed_hold(node['uuid']):
                        self.ensure_fake_port(node['uuid'], index)
                        self.ensure_fake_power_off(node['uuid'])
                elif self.node(node['uuid']).get('maintenance') and self.seed_hold_path(node['uuid']).exists():
                    with self.seed_hold(node['uuid']):
                        pass
                print(f'{name}: {node["uuid"]} already configured; preserved', flush=True)
                continue
            if node is None:
                node = self.osc('baremetal', 'node', 'create', '--name', name,
                    '--driver', 'fake-hardware', '--boot-interface', 'fake',
                    '--deploy-interface', 'fake', '--power-interface', 'fake',
                    '--management-interface', 'fake', '--network-interface', 'noop',
                    '--resource-class', 'baremetal', '--property', 'cpus=1',
                    '--property', 'memory_mb=4096', '--property', 'local_gb=5',
                    '--property', 'cpu_arch=aarch64', ironic=True)
                selected[index] = node
            identifier = node['uuid']
            with self.seed_hold(identifier):
                if self.backend == 'fake':
                    self.ensure_fake_port(identifier, index)
                self.osc('baremetal', 'node', 'set', identifier, '--resource-class', 'baremetal', output=False, ironic=True)
                args = ['baremetal', 'node', 'set', identifier, '--no-automated-clean']
                if self.backend == 'vm':
                    args += ['--name', name]
                self.osc(*args, output=False, ironic=True)
                current = self.node(identifier)
                ensure_reseedable(current)
                for command in trait_commands(identifier, profile, current.get('traits', [])):
                    self.osc(*command, output=False, ironic=True)
            current = self.node(identifier)
            if self.foreign_maintenance(current):
                raise RuntimeError(f'{identifier}: operator maintenance began during seed; refusing provisioning')
            ensure_reseedable(current)
            state = current['provision_state']
            if state == 'enroll':
                self.osc('baremetal', 'node', 'manage', identifier, '--wait', '180', output=False, ironic=True)
                state = self.node(identifier)['provision_state']
            if state == 'manageable':
                self.osc('baremetal', 'node', 'provide', identifier, '--wait', '180', output=False, ironic=True)
            if self.backend == 'fake':
                with self.seed_hold(identifier):
                    self.ensure_fake_power_off(identifier)
            print(f'{name}: {identifier} {profile}', flush=True)
        self.seed_flavors()
        # Ironic nova-compute publishes traits asynchronously.
        for (_, profile), selected_node, action in zip(desired, selected, actions):
            if action == 'held':
                continue
            identifier = selected_node['uuid']
            node = self.node(identifier)
            if self.foreign_maintenance(node):
                continue
            idle = node.get('provision_state') == 'available' and not node.get('instance_uuid')
            poll(lambda: self.provider_ready(identifier, profile, idle=idle), bool, timeout=180)
        self.discover_hosts()

    def seed_hold_path(self, identifier):
        state = Path(os.getenv('LAB_STATE_DIR', '/opt/stack/lab-state'))
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        suffix = hashlib.sha256(identifier.encode()).hexdigest()
        return state / f'seed-maintenance-{suffix}.json'

    def foreign_maintenance(self, node):
        if not node.get('maintenance'):
            return False
        try:
            record = json.loads(self.seed_hold_path(node['uuid']).read_text())
        except FileNotFoundError:
            return True
        return not (record.get('node') == node['uuid'] and record.get('reason')
                    and record['reason'] == node.get('maintenance_reason'))

    @contextmanager
    def seed_hold(self, identifier):
        path = self.seed_hold_path(identifier)
        with path.with_suffix('.lock').open('a') as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = self.node(identifier)
            if self.foreign_maintenance(before):
                raise RuntimeError(f'{identifier}: operator maintenance; refusing seed mutation')
            ensure_reseedable(before)
            reason = before.get('maintenance_reason')
            if not before.get('maintenance'):
                reason = 'ironic-lab seed ' + uuid.uuid4().hex
                descriptor, temporary = tempfile.mkstemp(prefix='.seed-maintenance-', dir=path.parent)
                try:
                    with os.fdopen(descriptor, 'w') as target:
                        json.dump({'node': identifier, 'reason': reason}, target)
                        target.flush()
                        os.fsync(target.fileno())
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                # Save proof before the API call so a lost response is resumable.
                self.osc('baremetal', 'node', 'maintenance', 'set', identifier,
                         '--reason', reason, output=False, ironic=True)
            entered = False
            completed = False
            try:
                held = self.node(identifier)
                ensure_reseedable(held)
                if not held.get('maintenance'):
                    raise RuntimeError(f'{identifier}: maintenance hold was not established')
                if held.get('maintenance_reason') != reason:
                    raise RuntimeError(f'{identifier}: maintenance ownership changed; refusing mutation')
                entered = True
                yield
                completed = True
            finally:
                # A failed mutation may leave a partially applied profile. Keep
                # its hold and proof until a later successful seed repairs it.
                if completed or not entered:
                    current = self.node(identifier)
                    if current.get('maintenance'):
                        if current.get('maintenance_reason') != reason:
                            raise RuntimeError(f'{identifier}: maintenance ownership changed; refusing release')
                        self.osc('baremetal', 'node', 'maintenance', 'unset', identifier,
                                 output=False, ironic=True)
                    path.unlink(missing_ok=True)

    def seed_flavors(self):
        # A flavor can reference a model absent from this backend's nodes.
        # Register its vocabulary so Placement returns no candidates rather
        # than rejecting the query as an unknown trait. PUT is idempotent.
        for trait in sorted(LAB_TRAITS):
            self.osc('trait', 'create', trait, output=False)
        state = Path(os.getenv('LAB_STATE_DIR', '/opt/stack/lab-state'))
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = state / 'flavor-ownership.json'
        with (state / 'flavor-ownership.lock').open('a') as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            journal = json.loads(path.read_text()) if path.exists() else {}
            def save():
                descriptor, temporary = tempfile.mkstemp(prefix='.flavor-ownership-', dir=state)
                try:
                    with os.fdopen(descriptor, 'w') as target:
                        json.dump(journal, target, indent=2)
                        target.write('\n')
                        target.flush()
                        os.fsync(target.fileno())
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            flavors = self.osc('flavor', 'list')
            for profile in PROFILES:
                name = 'lab-' + profile
                matches = [item for item in flavors if item['Name'] == name]
                if len(matches) > 1:
                    raise RuntimeError(f'flavor {name} is ambiguous; refusing to overwrite')
                if not matches:
                    # Pin the UUID before the API call: a lost create response
                    # cannot cause us to adopt someone else's same-name flavor.
                    identifier = journal.setdefault(name, str(uuid.uuid4()))
                    save()
                    self.osc('flavor', 'create', name, '--id', identifier,
                             '--ram', '512', '--vcpus', '1', '--disk', '1')
                actual = self.osc('flavor', 'show', name)
                actual_props = actual.get('properties', {})
                if flavor_matches(actual_props, profile):
                    continue
                identifier = actual.get('id', actual.get('ID'))
                scheduling = {key: str(value) for key, value in actual_props.items()
                              if key.startswith(('resources:', 'trait:'))}
                desired = flavor_properties(profile)
                owned_partial = (journal.get(name) == identifier
                                 and all(desired.get(key) == value for key, value in scheduling.items())
                                 and all(str(actual.get(key)) == value for key, value in
                                         [('ram', '512'), ('vcpus', '1'), ('disk', '1')]))
                if not owned_partial:
                    raise RuntimeError(f'flavor {name} exists with different properties; refusing to overwrite')
                args = ['flavor', 'set', identifier]
                for key, value in desired.items():
                    args += ['--property', f'{key}={value}']
                self.osc(*args, output=False)
                if not flavor_matches(self.osc('flavor', 'show', identifier).get('properties', {}), profile):
                    raise RuntimeError(f'flavor {name}: extra specs did not converge')

    def discover_hosts(self):
        # Initial DevStack discovery can run before Ironic has any nodes.
        # --by-service also discovers Ironic's single compute host for all nodes.
        command = ['/opt/stack/data/venv/bin/nova-manage', '--config-file', '/etc/nova/nova.conf',
                   'cell_v2', 'discover_hosts', '--by-service']
        try:
            subprocess.run(command, text=True, capture_output=True, timeout=180, check=True)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f'Nova cell host discovery failed: {error.stderr.strip()}') from error

    def provider_ready(self, identifier, profile, idle=True):
        try:
            traits = self.placement(f'/resource_providers/{identifier}/traits')['traits']
            inventories = self.placement(f'/resource_providers/{identifier}/inventories')['inventories']
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise
        return (set(PROFILES[profile]).issubset(traits)
                and inventories.get('CUSTOM_BAREMETAL', {}).get('total') == 1
                and (not idle or inventories['CUSTOM_BAREMETAL'].get('reserved') == 0))

    def candidates(self, profile):
        from urllib.parse import urlencode
        params = {'resources': 'CUSTOM_BAREMETAL:1'}
        if PROFILES[profile]:
            params['required'] = ','.join(PROFILES[profile])
        return self.placement('/allocation_candidates?' + urlencode(params))

    def inspect(self, profile):
        print('Raw Placement candidates; Nova may apply additional request constraints.')
        print(json.dumps(self.candidates(profile), indent=2))
        for node in self.node_list():
            identifier = node['uuid']
            print(json.dumps({'node': node, 'inventories': self.placement(f'/resource_providers/{identifier}/inventories'),
                'traits': self.placement(f'/resource_providers/{identifier}/traits')}, indent=2))

    def boot_image(self):
        image = os.getenv('LAB_IMAGE')
        if image:
            identifiers = [image]
        else:
            images = self.osc('image', 'list', '--status', 'active')
            identifiers = sorted(item['ID'] for item in images
                                 if item['Name'] == 'cirros-0.6.3-aarch64-disk')
            if not identifiers:
                raise RuntimeError('set LAB_IMAGE to one bootable ARM64 image UUID/name')
        fingerprints = set()
        for identifier in identifiers:
            details = self.osc('image', 'show', identifier)
            properties = details.get('properties') or {}
            if details.get('disk_format') not in ('qcow2', 'raw'):
                raise RuntimeError(f'{identifier}: LAB_IMAGE must use qcow2 or raw disk format')
            architecture = properties.get('architecture')
            if architecture and architecture != 'aarch64':
                raise RuntimeError(f'{identifier}: LAB_IMAGE must use aarch64 architecture')
            fingerprints.add((details.get('checksum'), properties.get('os_hash_value')))
        if len(fingerprints) != 1:
            raise RuntimeError('conflicting lab disk images; set LAB_IMAGE to one image UUID')
        return identifiers[0]

    def exact_servers(self, name):
        return [server for server in self.osc('server', 'list', '--name', name)
                if server.get('Name', server.get('name')) == name]

    def create(self, profile, name, extra=()):
        image = self.boot_image()
        network = os.getenv('LAB_NETWORK', 'private')
        if self.exact_servers(name):
            raise RuntimeError(f'server name {name} already exists; refusing to adopt it')
        try:
            return self.osc('server', 'create', name, '--flavor', 'lab-' + profile,
                            '--image', image, '--network', network, *extra)['id']
        except (RuntimeError, subprocess.TimeoutExpired, KeyError, json.JSONDecodeError):
            matches = self.exact_servers(name)
            if len(matches) == 1:
                return matches[0].get('ID', matches[0].get('id'))
            if len(matches) > 1:
                raise RuntimeError(f'lost create response for {name}: ambiguous exact-name recovery')
            raise

    def wait_candidates(self, profile):
        return poll(lambda: self.candidates(profile),
                    lambda value: bool(value.get('allocation_requests')), timeout=180)

    def server_done(self, identifier):
        return poll(lambda: self.osc('server', 'show', identifier),
                    lambda server: server['status'] in ('ACTIVE', 'ERROR'), timeout=self.timeout)

    def assert_active(self, identifier, profile):
        server = self.server_done(identifier)
        if server['status'] != 'ACTIVE':
            raise AssertionError(f'expected ACTIVE: {server}')
        node = poll(lambda: next((n for n in self.node_list() if n.get('instance_uuid') == identifier), None),
                    bool, timeout=60)
        traits = self.placement(f"/resource_providers/{node['uuid']}/traits")['traits']
        if not set(PROFILES[profile]).issubset(traits):
            raise AssertionError(f'{identifier}: selected mismatching node {node}')
        allocations = self.placement(f'/allocations/{identifier}')['allocations']
        resources = {provider: allocation['resources'] for provider, allocation in allocations.items()}
        if resources != {node['uuid']: {'CUSTOM_BAREMETAL': 1}}:
            raise AssertionError(f'expected exactly one whole node allocation: {allocations}')
        print(json.dumps({'server': identifier, 'profile': profile, 'node': node['uuid'],
                          'traits': traits, 'allocations': allocations}, indent=2), flush=True)
        return node['uuid']

    def assert_no_host(self, identifier):
        server = self.server_done(identifier)
        fault = server.get('fault', {})
        if server['status'] != 'ERROR' or 'No valid host' not in json.dumps(fault) and 'NoValidHost' not in json.dumps(fault):
            raise AssertionError(f'expected NoValidHost: {server}')
        allocations = self.placement(f'/allocations/{identifier}')['allocations']
        if allocations:
            raise AssertionError(f'NoValidHost server {identifier} retained allocations: {allocations}')
        print(f'{identifier}: ERROR / NoValidHost as expected', flush=True)

    def verify(self):
        created = []
        selected = []
        prefix = 'lab-check-' + uuid.uuid4().hex[:8]
        try:
            for profile in gpu_profiles(self.backend):
                count = sum(p == profile for _, p in nodes(self.backend))
                for index in range(count):
                    self.wait_candidates(profile)
                    identifier = self.create(profile, f'{prefix}-{profile}-{index}')
                    created.append(identifier)
                    selected.append(self.assert_active(identifier, profile))
                identifier = self.create(profile, f'{prefix}-{profile}-exhausted')
                created.append(identifier)
                self.assert_no_host(identifier)
            identifier = self.create('impossible', f'{prefix}-impossible')
            created.append(identifier)
            self.assert_no_host(identifier)
        finally:
            failures = []
            for identifier in created:
                try:
                    self.osc('server', 'delete', identifier, '--wait', output=False)
                    poll(lambda: self.placement(f'/allocations/{identifier}')['allocations'], lambda value: not value, timeout=180)
                except Exception as error:
                    failures.append(str(error))
            for identifier in selected:
                try:
                    poll(lambda: self.node(identifier), lambda value: value['provision_state'] == 'available' and not value.get('instance_uuid'), timeout=self.timeout)
                except Exception as error:
                    failures.append(str(error))
            if failures:
                raise RuntimeError('acceptance cleanup failed: ' + '; '.join(failures))
        if self.backend == 'vm':
            print('Scheduling passed. Real IPA/image-write/SSH acceptance requires the separate VM boot check.')
        else:
            print('Fake scheduling acceptance passed. ACTIVE is simulated; no guest OS was booted.')

    def services(self):
        suffix = uuid.uuid4().hex[:8]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source.raw'
            target = Path(directory) / 'download.raw'
            source.write_bytes(os.urandom(4096))
            image = self.osc('image', 'create', 'lab-check-image-' + suffix, '--disk-format', 'raw',
                             '--container-format', 'bare', '--file', source)['id']
            try:
                self.osc('image', 'show', image)
                self.osc('image', 'save', image, '--file', target, output=False)
                if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(target.read_bytes()).digest():
                    raise AssertionError('Glance roundtrip checksum mismatch')
            finally:
                self.osc('image', 'delete', image, output=False)
        volume = self.osc('volume', 'create', 'lab-check-volume-' + suffix, '--size', '1')['id']
        try:
            poll(lambda: self.osc('volume', 'show', volume), lambda value: value['status'] in ('available', 'error'), timeout=180)
            if self.osc('volume', 'show', volume)['status'] != 'available':
                raise AssertionError('Cinder volume did not become available')
        finally:
            self.delete_volume(volume)
        print('Glance checksum roundtrip and Cinder volume lifecycle passed; attachment and Horizon login are separate checks.')

    def delete_volume(self, identifier):
        self.osc('volume', 'delete', identifier, output=False)
        poll(lambda: self.osc('volume', 'list'),
             lambda values: identifier not in {value.get('ID', value.get('id')) for value in values},
             timeout=180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=['fake', 'vm'], default='fake')
    parser.add_argument('command', choices=['seed', 'candidates', 'verify', 'services'])
    parser.add_argument('profile', choices=list(PROFILES), nargs='?', default='a100')
    args = parser.parse_args()
    cloud = Cloud(args.backend)
    if args.command == 'candidates':
        cloud.inspect(args.profile)
    else:
        getattr(cloud, args.command)()


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, TimeoutError, AssertionError) as error:
        sys.exit(str(error))
