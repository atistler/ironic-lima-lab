"""Safety contracts at the Lima boundary."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import tempfile
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / 'scripts/lab.py'


class HostTests(unittest.TestCase):
    def load(self):
        self.assertTrue(SOURCE.exists(), 'host lifecycle implementation is missing')
        spec = importlib.util.spec_from_file_location('lab_host', SOURCE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_fake_never_requests_nested_virtualization_or_host_mounts(self):
        config = self.load().vm_config('fake', 4, 8, 'auto')
        self.assertFalse(config['nestedVirtualization'])
        self.assertEqual(config['mounts'], [])
        self.assertEqual(config['memory'], '8GiB')
        self.assertTrue(all(p['hostIP'] == '127.0.0.1' for p in config['portForwards']))

    def test_explicit_tcg_does_not_request_nested_kvm(self):
        config = self.load().vm_config('vm', 4, 16, 'tcg')
        self.assertFalse(config['nestedVirtualization'])
        self.assertTrue(self.load().vm_config('vm', 4, 16, 'auto')['nestedVirtualization'])

    def test_restarting_cannot_silently_change_hardware_or_accelerator(self):
        mod = self.load()
        saved = {'backend': 'vm', 'cpus': 4, 'memory': 16, 'accelerator': 'auto', 'node_memory': 4096}
        mod.check_existing(saved, dict(saved))
        for key, value in [('backend', 'fake'), ('memory', 8), ('accelerator', 'tcg'), ('node_memory', 512)]:
            changed = dict(saved, **{key: value})
            with self.assertRaises(ValueError):
                mod.check_existing(saved, changed)

    def test_lima_json_stream_handles_multiple_vms_and_empty_list(self):
        mod = self.load()
        self.assertEqual(mod.parse_instances(''), [])
        self.assertEqual(mod.parse_instances('{"name":"a"}\n{"name":"b"}\n'), [{'name': 'a'}, {'name': 'b'}])

    def test_down_refuses_unowned_vm(self):
        mod = self.load()
        with tempfile.TemporaryDirectory() as state, \
             patch.object(mod, 'STATE', Path(state)), \
             patch.object(mod.shutil, 'which', return_value='/usr/bin/limactl'), \
             patch.object(mod, 'instances', return_value=[{'name': 'ironic-fake', 'status': 'Running'}]), \
             patch.object(mod, 'run') as run:
            with self.assertRaises(SystemExit):
                mod.main(['down'])
            run.assert_not_called()

    def test_disk_reserve_distinguishes_new_install_from_existing_vm(self):
        mod = self.load()
        requested = {'backend': 'fake', 'memory': 6, 'node_memory': 4096}
        with patch.object(mod.platform, 'system', return_value='Darwin'), \
             patch.object(mod.platform, 'machine', return_value='arm64'), \
             patch.object(mod, 'run', return_value=SimpleNamespace(stdout=str(24 * 2**30))), \
             patch.object(mod.shutil, 'disk_usage', return_value=SimpleNamespace(free=19 * 2**30)):
            with self.assertRaisesRegex(ValueError, '20 GiB'):
                mod.preflight([], requested, 'ironic-fake')
            mod.preflight([{'name': 'ironic-fake', 'status': 'Stopped'}], requested, 'ironic-fake')
            with patch.object(mod.shutil, 'disk_usage', return_value=SimpleNamespace(free=4 * 2**30)):
                with self.assertRaisesRegex(ValueError, '5 GiB'):
                    mod.preflight([{'name': 'ironic-fake', 'status': 'Stopped'}], requested, 'ironic-fake')

    def test_two_gib_host_reserve_and_explicit_memory_overcommit(self):
        mod = self.load()
        current = [{'name': 'latch-arm64', 'status': 'Running', 'memory': 8 * 2**30}]
        requested = {'backend': 'fake', 'memory': 14, 'node_memory': 3072}
        with patch.object(mod.platform, 'system', return_value='Darwin'), \
             patch.object(mod.platform, 'machine', return_value='arm64'), \
             patch.object(mod, 'run', return_value=SimpleNamespace(stdout=str(24 * 2**30))), \
             patch.object(mod.shutil, 'disk_usage', return_value=SimpleNamespace(free=40 * 2**30)):
            mod.preflight(current, requested, 'ironic-fake')
            requested['memory'] = 15
            with self.assertRaisesRegex(ValueError, 'less than 2 GiB'):
                mod.preflight(current, requested, 'ironic-fake')
            mod.preflight(current, requested, 'ironic-fake', allow_memory_overcommit=True)
            requested.update(backend='vm', memory=12, node_count=3, accelerator='tcg')
            with self.assertRaisesRegex(ValueError, 'all configured backing nodes'):
                mod.preflight(current, requested, 'ironic-vm')
            mod.preflight(current, requested, 'ironic-vm', allow_memory_overcommit=True)
            with patch.object(mod.shutil, 'disk_usage', return_value=SimpleNamespace(free=4 * 2**30)):
                with self.assertRaisesRegex(ValueError, '20 GiB'):
                    mod.preflight(current, requested, 'ironic-vm', allow_memory_overcommit=True)

    def test_settings_preserve_saved_low_memory_profile_and_explicit_overrides(self):
        mod = self.load()
        options = mod.parser().parse_args(['up', '--backend', 'vm'])
        saved = dict(backend='vm', cpus=4, memory=10, accelerator='auto',
                     node_memory=2048, node_count=3, deploy_timeout=3600)
        self.assertEqual(mod.requested_settings(options, saved), saved)
        options.memory = 12
        self.assertEqual(mod.requested_settings(options, saved), dict(saved, memory=12))
        self.assertEqual(saved['memory'], 10)

    def test_fresh_settings_retain_backend_defaults_and_tcg_deadline(self):
        mod = self.load()
        for backend, accelerator, memory, timeout in (
                ('fake', 'auto', 8, 2400), ('vm', 'auto', 16, 2400),
                ('vm', 'tcg', 16, 7200)):
            with self.subTest(backend=backend, accelerator=accelerator):
                options = mod.parser().parse_args(['up', '--backend', backend,
                                                  '--accelerator', accelerator])
                self.assertEqual(mod.requested_settings(options, {}), {
                    'backend': backend, 'accelerator': accelerator, 'cpus': 4,
                    'memory': memory, 'node_memory': 4096, 'node_count': 2,
                    'deploy_timeout': timeout})

    def test_failed_preflight_cannot_create_state_or_access_guest(self):
        mod = self.load()
        options = mod.parser().parse_args(['up', '--backend', 'vm'])
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mod, 'STATE', Path(tmp) / 'state'), \
             patch.object(mod, 'preflight', side_effect=ValueError('insufficient memory')), \
             patch.object(mod, 'run') as run, \
             patch.object(mod, 'sync_guest') as sync:
            with self.assertRaisesRegex(ValueError, 'insufficient memory'):
                mod.start_lab(options, [], None, {})
            self.assertFalse(mod.STATE.exists())
            run.assert_not_called()
            sync.assert_not_called()

    def test_create_must_bind_ownership_before_start_or_guest_access(self):
        mod = self.load()
        options = mod.parser().parse_args(['up', '--backend', 'vm'])
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mod, 'STATE', Path(tmp)), \
             patch.object(mod, 'preflight'), \
             patch.object(mod, 'instances', return_value=[{'name': 'ironic-vm'}]), \
             patch.object(mod, 'recover_creation', side_effect=ValueError('token mismatch')), \
             patch.object(mod, 'run') as run, \
             patch.object(mod, 'sync_guest') as sync:
            with self.assertRaisesRegex(ValueError, 'token mismatch'):
                mod.start_lab(options, [], None, {})
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[:2], ('limactl', 'create'))
            pending = json.loads((Path(tmp) / 'vm/settings.json').read_text())
            self.assertTrue(pending['creation_token'])
            self.assertNotIn('ownership', pending)
            sync.assert_not_called()


if __name__ == '__main__':
    unittest.main()
