"""Persistence checks retain the existing server and clean only owned resources."""
import hashlib
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PATH = Path(__file__).parents[1] / 'guest' / 'persistence-check.py'
spec = importlib.util.spec_from_file_location('persistence', PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def immediate(observe, accept, **kwargs):
    value = observe()
    if not accept(value):
        raise TimeoutError(str(value))
    return value


class PersistenceTests(unittest.TestCase):
    def test_fake_shutoff_starts_once_without_ssh(self):
        cloud = Mock(backend='fake', unsafe=True)
        cloud.node.side_effect = lambda identifier: {'instance_uuid': 'server1', 'power_state': 'power off'}
        cloud.placement.return_value = {'allocations': {'node1': {'resources': {'CUSTOM_BAREMETAL': 1}}}}
        cloud.assert_active.return_value = 'node1'
        statuses = iter(['SHUTOFF', 'SHUTOFF', 'ACTIVE'])
        def osc(*args, **kwargs):
            if args[:2] == ('server', 'show'):
                return {'status': next(statuses)}
            if args[:2] == ('volume', 'show'):
                return {'status': 'available'}
            if args[:2] == ('image', 'save'):
                Path(args[4]).write_bytes(b'original image')
        cloud.osc.side_effect = osc
        def bounded(observe, accept, **kwargs):
            for _ in range(5):
                value = observe()
                if accept(value):
                    return value
            raise TimeoutError('bounded mock exhausted')
        record = {'backend': 'fake', 'phase': 'prepared', 'server': 'server1', 'node': 'node1',
                  'profile': 'cpu', 'volume': 'volume1', 'image': 'image1',
                  'checksum': hashlib.sha256(b'original image').hexdigest()}
        with tempfile.TemporaryDirectory() as directory, patch.object(mod, 'guest_marker') as login:
            mod.check(cloud, SimpleNamespace(poll=bounded), object(), Path(directory) / 'state.json', record)
            login.assert_not_called()
        starts = [call for call in cloud.osc.call_args_list if call.args[:2] == ('server', 'start')]
        self.assertEqual(len(starts), 1)
        self.assertEqual(record['phase'], 'checked')

    def test_reconcile_does_not_start_booting_server_and_fails_on_error(self):
        cloud = Mock()
        cloud.node.return_value = {'instance_uuid': 'server1', 'power_state': 'power on'}
        cloud.placement.return_value = {'allocations': {'node1': {'resources': {'CUSTOM_BAREMETAL': 1}}}}
        cloud.osc.side_effect = [{'status': 'BUILD'}, {'status': 'ERROR'}]
        with tempfile.TemporaryDirectory() as directory:
            ready = mod.resume_probe(cloud, Path(directory) / 'state.json',
                                     {'server': 'server1', 'node': 'node1'})
            self.assertFalse(ready())
            with self.assertRaisesRegex(AssertionError, 'entered ERROR'):
                ready()
        self.assertTrue(all(call.args[:2] == ('server', 'show') for call in cloud.osc.call_args_list))

    def test_late_shutoff_during_ssh_poll_starts_once_and_waits_for_boot(self):
        record = {'backend': 'vm', 'phase': 'prepared', 'server': 'server1', 'node': 'node1',
                  'profile': 'a100', 'volume': 'volume1', 'image': 'image1',
                  'token': 'original-marker', 'key_path': '/private/key',
                  'checksum': hashlib.sha256(b'original image').hexdigest()}
        cloud = Mock(backend='vm', unsafe=True)
        # Initial node/Nova values are stale. Nova notices SHUTOFF only after
        # the first failed SSH probe, then transitions through a delayed start.
        cloud.node.return_value = {'instance_uuid': 'server1', 'power_state': 'power on'}
        cloud.placement.return_value = {'allocations': {'node1': {'resources': {'CUSTOM_BAREMETAL': 1}}}}
        cloud.assert_active.return_value = 'node1'
        statuses = iter(['ACTIVE', 'ACTIVE', 'ACTIVE', 'SHUTOFF', 'BUILD', 'SHUTOFF', 'ACTIVE'])
        def osc(*args, **kwargs):
            if args[:2] == ('server', 'show'):
                return {'status': next(statuses), 'addresses': {}}
            if args[:2] == ('volume', 'show'):
                return {'status': 'available'}
            if args[:2] == ('image', 'save'):
                Path(args[4]).write_bytes(b'original image')
        cloud.osc.side_effect = osc
        acceptance = SimpleNamespace(neutron=Mock(return_value=[]),
            server_addresses=Mock(return_value=['10.0.0.5']),
            ssh_probe=Mock(side_effect=[SimpleNamespace(returncode=255, stdout=''),
                                       SimpleNamespace(returncode=0, stdout='original-marker')]))
        def bounded(observe, accept, **kwargs):
            for _ in range(10):
                value = observe()
                if accept(value):
                    return value
            raise TimeoutError('bounded mock exhausted')
        with tempfile.TemporaryDirectory() as directory:
            mod.check(cloud, SimpleNamespace(poll=bounded), acceptance, Path(directory) / 'state.json', record)
        starts = [call for call in cloud.osc.call_args_list if call.args[:2] == ('server', 'start')]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0].args[2], 'server1')
        self.assertEqual(acceptance.ssh_probe.call_count, 2)
        self.assertEqual(record['status_after_resume'], 'ACTIVE')
        self.assertEqual(record['phase'], 'checked')

    def test_shutoff_starts_same_server_and_proves_existing_disk_marker(self):
        record = {'backend': 'vm', 'phase': 'prepared', 'server': 'server1', 'node': 'node1',
                  'profile': 'a100', 'volume': 'volume1', 'image': 'image1',
                  'checksum': hashlib.sha256(b'original image').hexdigest()}
        cloud = Mock(backend='vm', unsafe=True)
        cloud.node.return_value = {'instance_uuid': 'server1', 'power_state': 'power off'}
        cloud.placement.return_value = {'allocations': {'node1': {'generation': 5, 'resources': {'CUSTOM_BAREMETAL': 1}}}}
        cloud.assert_active.return_value = 'node1'
        def osc(*args, **kwargs):
            if args[:2] == ('server', 'show'):
                return {'status': 'SHUTOFF'}
            if args[:2] == ('volume', 'show'):
                return {'status': 'available'}
            if args[:2] == ('image', 'save'):
                Path(args[4]).write_bytes(b'original image')
        cloud.osc.side_effect = osc
        with tempfile.TemporaryDirectory() as directory, patch.object(mod, 'guest_marker', return_value={'persistent_file': '/home/cirros/marker'}) as login:
            path = Path(directory) / 'state.json'
            mod.check(cloud, SimpleNamespace(poll=immediate), object(), path, record)
            cloud.osc.assert_any_call('server', 'start', 'server1', output=False)
            cloud.create.assert_not_called()
            self.assertTrue(record['explicit_start_after_resume'])
            self.assertEqual(record['phase'], 'checked')
            self.assertNotIn('write', login.call_args.kwargs)

    def test_changed_node_or_extra_allocation_is_refused(self):
        cloud = Mock()
        record = {'server': 'server1', 'node': 'node1'}
        cloud.node.return_value = {'instance_uuid': 'other-server'}
        with self.assertRaisesRegex(AssertionError, 'original Ironic'):
            mod.association(cloud, record)
        cloud.node.return_value = {'instance_uuid': 'server1'}
        cloud.placement.return_value = {'allocations': {'node1': {'resources': {'CUSTOM_BAREMETAL': 1, 'VCPU': 1}}}}
        with self.assertRaisesRegex(AssertionError, 'whole-node'):
            mod.association(cloud, record)

    def test_partial_prepare_cleanup_uses_exact_planned_name_only(self):
        cloud = Mock(timeout=30)
        record = {'backend': 'fake', 'volume_name': 'lab-persist-unique', 'phase': 'preparing'}
        cloud.osc.return_value = [{'ID': 'owned', 'Name': 'lab-persist-unique'},
                                  {'ID': 'unrelated', 'Name': 'lab-persist-unique-other'}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            mod.save(path, record)
            mod.cleanup(cloud, SimpleNamespace(poll=immediate), path, record)
            self.assertFalse(path.exists())
        cloud.delete_volume.assert_called_once_with('owned')
        self.assertEqual(cloud.osc.call_count, 1)

    def test_duplicate_planned_names_are_refused(self):
        cloud = Mock()
        cloud.osc.return_value = [{'ID': 'one', 'Name': 'planned'}, {'ID': 'two', 'Name': 'planned'}]
        with self.assertRaisesRegex(RuntimeError, 'ambiguous'):
            mod.resolve_owned(cloud, {'image_name': 'planned'}, 'image')


if __name__ == '__main__':
    unittest.main()
