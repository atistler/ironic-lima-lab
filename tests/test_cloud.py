import importlib.util
import pathlib
import unittest

PATH = pathlib.Path(__file__).parents[1] / 'guest' / 'lab-openstack.py'

class CloudModule:
    def load(self):
        self.assertTrue(PATH.exists(), 'cloud helper is implemented')
        spec = importlib.util.spec_from_file_location('cloud', PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class CloudTests(CloudModule, unittest.TestCase):
    def test_exact_profiles_and_backend_inventory(self):
        cloud = self.load()
        self.assertEqual([p for _, p in cloud.nodes('fake')], ['cpu', 'cpu', 'a100', 'a100', 'h100', 'h100', 'mi350p', 'mi350p'])
        self.assertEqual([p for _, p in cloud.nodes('vm')], ['a100', 'h100'])
        self.assertEqual(cloud.PROFILES['a100'], ['CUSTOM_GPU_A100', 'CUSTOM_GPU_COUNT_4'])
        self.assertEqual(cloud.PROFILES['h100'], ['CUSTOM_GPU_H100', 'CUSTOM_GPU_COUNT_8'])
        self.assertEqual(cloud.PROFILES['impossible'], ['CUSTOM_GPU_A100', 'CUSTOM_GPU_COUNT_8'])

    def test_flavors_disable_standard_resources_and_require_whole_node(self):
        cloud = self.load()
        props = cloud.flavor_properties('a100')
        self.assertEqual(props['resources:CUSTOM_BAREMETAL'], '1')
        for resource in ['VCPU', 'MEMORY_MB', 'DISK_GB']:
            self.assertEqual(props['resources:' + resource], '0')
        self.assertEqual(props['trait:CUSTOM_GPU_A100'], 'required')
        self.assertEqual(props['trait:CUSTOM_GPU_COUNT_4'], 'required')

    def test_active_nodes_must_not_be_reseeded(self):
        cloud = self.load()
        for state in ['active', 'deploying', 'cleaning', 'error', 'deploy failed']:
            with self.assertRaisesRegex(RuntimeError, 'refusing'):
                cloud.ensure_reseedable({'uuid': 'abc', 'provision_state': state})
        cloud.ensure_reseedable({'uuid': 'abc', 'provision_state': 'available'})

    def test_poll_is_bounded_and_reports_last_observation(self):
        cloud = self.load()
        with self.assertRaisesRegex(TimeoutError, 'BUILD'):
            cloud.poll(lambda: 'BUILD', lambda value: value == 'ACTIVE', timeout=0)

class SeedRegressionTests(CloudModule, unittest.TestCase):
    def test_cell_host_discovery_is_bounded_and_failure_is_reported(self):
        cloud = self.load()
        from unittest.mock import patch
        import subprocess
        with patch.object(cloud.subprocess, 'run') as run:
            cloud.Cloud('fake').discover_hosts()
            self.assertEqual(run.call_args.args[0], [
                '/opt/stack/data/venv/bin/nova-manage', '--config-file', '/etc/nova/nova.conf',
                'cell_v2', 'discover_hosts', '--by-service'])
            self.assertTrue(run.call_args.kwargs['check'])
            self.assertEqual(run.call_args.kwargs['timeout'], 180)
        with patch.object(cloud.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'nova-manage', stderr='discovery failed')):
            with self.assertRaisesRegex(RuntimeError, 'discovery failed'):
                cloud.Cloud('fake').discover_hosts()

    def test_matching_active_nodes_are_preserved_and_mismatches_refused(self):
        cloud = self.load()
        node = {'uuid': 'node1', 'name': 'lima-vm-1', 'provision_state': 'active',
                'instance_uuid': 'instance1', 'resource_class': 'baremetal',
                'traits': cloud.PROFILES['a100'], 'automated_clean': False}
        self.assertEqual(cloud.seed_action(node, 'lima-vm-1', 'a100'), 'skip')
        with self.assertRaisesRegex(RuntimeError, 'refusing'):
            cloud.seed_action(node, 'lima-vm-1', 'h100')
        node.update(provision_state='manageable', instance_uuid=None)
        self.assertEqual(cloud.seed_action(node, 'lima-vm-1', 'a100'), 'mutate')

    def test_cpu_traits_are_cleared_without_empty_set_command(self):
        cloud = self.load()
        self.assertEqual(cloud.trait_commands('node1', 'cpu', ['CUSTOM_GPU_A100']),
                         [['baremetal', 'node', 'trait', 'remove', 'node1', 'CUSTOM_GPU_A100']])
        self.assertEqual(cloud.trait_commands('node1', 'cpu'), [])
        self.assertEqual(cloud.trait_commands('node1', 'a100'),
                         [['baremetal', 'node', 'trait', 'add', 'node1', *sorted(cloud.PROFILES['a100'])]])

    def test_readiness_handles_not_yet_published_provider_and_checks_inventory(self):
        cloud = self.load()
        from urllib.error import HTTPError
        class FixtureCloud(cloud.Cloud):
            ready = False
            reserved = 0
            def placement(self, path):
                if not self.ready:
                    raise HTTPError(path, 404, 'Not Found', {}, None)
                if path.endswith('/traits'):
                    return {'traits': cloud.PROFILES['a100']}
                return {'inventories': {'CUSTOM_BAREMETAL': {'total': 1, 'reserved': self.reserved}}}
        fixture = FixtureCloud('fake')
        self.assertFalse(fixture.provider_ready('node1', 'a100'))
        fixture.ready = True
        self.assertTrue(fixture.provider_ready('node1', 'a100'))
        self.assertFalse(fixture.provider_ready('node1', 'h100'))
        fixture.reserved = 1
        self.assertFalse(fixture.provider_ready('node1', 'a100'))
        self.assertTrue(fixture.provider_ready('node1', 'a100', idle=False))

    def test_idle_fake_power_is_initialized_and_active_nodes_are_refused(self):
        cloud = self.load()
        class FixtureCloud(cloud.Cloud):
            state = 'available'
            power = None
            commands = []
            def node(self, identifier):
                return {'uuid': identifier, 'provision_state': self.state,
                        'power_state': self.power, 'target_power_state': None}
            def osc(self, *args, **kwargs):
                self.commands.append(args)
                self.power = 'power off'
        fixture = FixtureCloud('fake')
        fixture.ensure_fake_power_off('node1')
        self.assertEqual(fixture.commands, [('baremetal', 'node', 'power', 'off', 'node1')])
        fixture.ensure_fake_power_off('node1')
        self.assertEqual(len(fixture.commands), 1)
        fixture.state = 'active'
        with self.assertRaisesRegex(RuntimeError, 'refusing'):
            fixture.ensure_fake_power_off('node1')

class SchedulingAssertions(CloudModule, unittest.TestCase):
    def test_provider_generation_does_not_change_whole_node_allocation(self):
        cloud = self.load()
        class FixtureCloud(cloud.Cloud):
            allocations = {'node1': {'generation': 42, 'resources': {'CUSTOM_BAREMETAL': 1}}}
            def server_done(self, identifier):
                return {'status': 'ACTIVE'}
            def node_list(self):
                return [{'uuid': 'node1', 'instance_uuid': 'server1'}]
            def placement(self, path):
                return {'traits': cloud.PROFILES['a100']} if path.endswith('/traits') else {'allocations': self.allocations}
        fixture = FixtureCloud('fake')
        self.assertEqual(fixture.assert_active('server1', 'a100'), 'node1')
        fixture.allocations['node1']['resources']['VCPU'] = 1
        with self.assertRaisesRegex(AssertionError, 'whole node'):
            fixture.assert_active('server1', 'a100')
        fixture.allocations = {'node1': {'resources': {'CUSTOM_BAREMETAL': 1}},
                               'node2': {'resources': {'CUSTOM_BAREMETAL': 1}}}
        with self.assertRaisesRegex(AssertionError, 'whole node'):
            fixture.assert_active('server1', 'a100')

    def test_extra_flavor_scheduling_constraints_are_rejected(self):
        cloud = self.load()
        props = cloud.flavor_properties('cpu')
        self.assertTrue(cloud.flavor_matches(props, 'cpu'))
        self.assertFalse(cloud.flavor_matches({**props, 'trait:CUSTOM_GPU_H100': 'required'}, 'cpu'))
        self.assertFalse(cloud.flavor_matches({**props, 'resources:CUSTOM_EXTRA': '1'}, 'cpu'))
        self.assertTrue(cloud.flavor_matches({**props, 'description': 'my lab'}, 'cpu'))

    def test_volume_delete_waits_for_absence(self):
        cloud = self.load()
        class FixtureCloud(cloud.Cloud):
            remaining = True
            observations = 0
            def osc(self, *args, **kwargs):
                if args[:2] == ('volume', 'delete'):
                    return ''
                self.observations += 1
                if self.observations == 1:
                    return [{'ID': 'volume1', 'Status': 'deleting'}]
                self.remaining = False
                return []
        fixture = FixtureCloud('fake')
        fixture.delete_volume('volume1')
        self.assertFalse(fixture.remaining)

class TokenRefreshTests(CloudModule, unittest.TestCase):
    def test_expired_token_refreshes_once_and_retries_request(self):
        cloud = self.load()
        import io
        from unittest.mock import patch
        from urllib.error import HTTPError
        class FixtureCloud(cloud.Cloud):
            token_requests = 0
            def osc(self, *args, **kwargs):
                if args[:2] == ('token', 'issue'):
                    self.token_requests += 1
                    return {'id': f'token{self.token_requests}'}
                return [{'URL': 'http://placement.test'}]
        fixture = FixtureCloud('fake')
        def response(request, **kwargs):
            if request.get_header('X-auth-token') == 'token1':
                raise HTTPError(request.full_url, 401, 'Expired token', {}, None)
            return io.StringIO('{"inventories": {}}')
        with patch.object(cloud.urllib.request.OpenerDirector, 'open', staticmethod(response)):
            self.assertEqual(fixture.placement('/resource_providers/node1/inventories'), {'inventories': {}})
        self.assertEqual(fixture.token_requests, 2)

    def test_repeated_unauthorized_stops_after_one_refresh(self):
        cloud = self.load()
        from unittest.mock import patch
        from urllib.error import HTTPError
        class FixtureCloud(cloud.Cloud):
            token_requests = 0
            def osc(self, *args, **kwargs):
                if args[:2] == ('token', 'issue'):
                    self.token_requests += 1
                    return {'id': f'token{self.token_requests}'}
                return [{'URL': 'http://placement.test'}]
        fixture = FixtureCloud('fake')
        with patch.object(cloud.urllib.request.OpenerDirector, 'open', side_effect=HTTPError('http://placement.test', 401, 'Unauthorized', {}, None)):
            with self.assertRaises(HTTPError):
                fixture.placement('/resource_providers')
        self.assertEqual(fixture.token_requests, 2)

class FakePortRecoveryTests(CloudModule, unittest.TestCase):
    def fixture(self, owner=None):
        cloud = self.load()
        class FixtureCloud(cloud.Cloud):
            state = 'manageable'
            ports = [] if owner is None else [{'uuid': 'port1', 'node_uuid': owner, 'address': '52:54:00:fa:00:01'}]
            def node(self, identifier):
                return {'uuid': identifier, 'provision_state': self.state, 'instance_uuid': None}
            def osc(self, *args, **kwargs):
                if args[:3] == ('baremetal', 'port', 'list'):
                    return self.ports
                if args[:3] == ('baremetal', 'port', 'create'):
                    self.ports.append({'uuid': 'port1', 'node_uuid': args[4], 'address': args[5]})
                    return self.ports[-1]
                raise AssertionError(args)
        return FixtureCloud('fake')

    def test_existing_mutable_node_gets_missing_port_without_duplicates(self):
        fixture = self.fixture()
        fixture.ensure_fake_port('node1', 0)
        fixture.ensure_fake_port('node1', 0)
        self.assertEqual(fixture.ports, [{'uuid': 'port1', 'node_uuid': 'node1', 'address': '52:54:00:fa:00:01'}])

    def test_expected_mac_owned_by_another_node_is_refused(self):
        fixture = self.fixture('unrelated-node')
        with self.assertRaisesRegex(RuntimeError, 'another node'):
            fixture.ensure_fake_port('node1', 0)
        self.assertEqual(len(fixture.ports), 1)
        self.assertEqual(fixture.ports[0]['node_uuid'], 'unrelated-node')

    def test_active_node_port_repair_is_refused(self):
        fixture = self.fixture()
        fixture.state = 'active'
        with self.assertRaisesRegex(RuntimeError, 'refusing'):
            fixture.ensure_fake_port('node1', 0)
        self.assertEqual(fixture.ports, [])

class BootImageTests(CloudModule, unittest.TestCase):
    def fixture(self):
        cloud = self.load()
        class FixtureCloud(cloud.Cloud):
            images = [{'ID': 'uec', 'Name': 'cirros-0.6.3-aarch64-uec'},
                      {'ID': 'z-disk', 'Name': 'cirros-0.6.3-aarch64-disk'},
                      {'ID': 'a-disk', 'Name': 'cirros-0.6.3-aarch64-disk'}]
            metadata = {'disk_format': 'qcow2', 'checksum': 'identical', 'properties': {'architecture': 'aarch64'}}
            def osc(self, *args, **kwargs):
                if args[:2] == ('image', 'list'):
                    return self.images
                if args[:2] == ('image', 'show'):
                    return self.metadata
                raise AssertionError(args)
        return FixtureCloud('fake')

    def test_exact_disk_selection_ignores_uec_and_sorts_duplicate_ids(self):
        fixture = self.fixture()
        self.assertEqual(fixture.boot_image(), 'a-disk')

    def test_wrong_architecture_or_disk_format_is_refused(self):
        for key, value in [('disk_format', 'aki'), ('properties', {'architecture': 'x86_64'})]:
            fixture = self.fixture()
            fixture.metadata = {**fixture.metadata, key: value}
            with self.assertRaises(RuntimeError):
                fixture.boot_image()

    def test_architecture_can_be_absent(self):
        fixture = self.fixture()
        fixture.metadata = {**fixture.metadata, 'properties': {'os_hash_value': 'same-image'}}
        self.assertEqual(fixture.boot_image(), 'a-disk')

    def test_different_disk_content_requires_explicit_override(self):
        fixture = self.fixture()
        original = fixture.osc
        def different_content(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ('image', 'show'):
                return {**result, 'checksum': args[2]}
            return result
        fixture.osc = different_content
        with self.assertRaisesRegex(RuntimeError, 'conflicting.*LAB_IMAGE'):
            fixture.boot_image()

    def test_unknown_cirros_name_requires_explicit_override(self):
        fixture = self.fixture()
        fixture.images = [{'ID': 'other', 'Name': 'cirros-custom'}]
        with self.assertRaisesRegex(RuntimeError, 'LAB_IMAGE'):
            fixture.boot_image()

    def test_explicit_image_override_is_preserved(self):
        from unittest.mock import patch
        fixture = self.fixture()
        fixture.images = []
        with patch.dict('os.environ', {'LAB_IMAGE': 'operator-image'}):
            self.assertEqual(fixture.boot_image(), 'operator-image')

if __name__ == '__main__':
    unittest.main()
