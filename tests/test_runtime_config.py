import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('guest.runtime', Path(__file__).resolve().parents[1] / 'guest/runtime_config.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class RuntimeTests(unittest.TestCase):
    def test_deadline_changes_preserve_other_sections_and_skip_equal_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'ironic.conf'
            path.write_text('[DEFAULT]\nfoo = keep\n[conductor]\ndeploy_callback_timeout=2400\nworkers_pool_size=16\n[pxe]\nbar=keep\n')
            self.assertFalse(runtime.apply(path, 2400))
            self.assertTrue(runtime.apply(path, 7200))
            self.assertIn('deploy_callback_timeout = 7200', path.read_text())
            self.assertIn('workers_pool_size=16\n[pxe]\nbar=keep', path.read_text())
            self.assertFalse(runtime.apply(path, 7200))

    def test_missing_section_is_added_without_touching_original(self):
        self.assertEqual(runtime.callback_config('[DEFAULT]\nx=1\n', 7000),
                         '[DEFAULT]\nx=1\n\n[conductor]\ndeploy_callback_timeout = 7000\n')

    def test_atomic_replacement_retains_permissions_and_restart_marker(self):
        import os
        from guest import config_files
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'ironic.conf'
            marker = Path(tmp) / 'restart-pending'
            original = '[conductor]\ndeploy_callback_timeout = 2400\n'
            path.write_text(original)
            os.chmod(path, 0o640)
            before = path.stat()
            with patch.object(config_files.os, 'replace', side_effect=OSError('interrupted')):
                with self.assertRaises(OSError):
                    runtime.apply(path, 7200, marker)
            self.assertEqual(path.read_text(), original)
            self.assertTrue(marker.exists())
            self.assertTrue(runtime.apply(path, 7200, marker))
            after = path.stat()
            self.assertEqual(after.st_mode, before.st_mode)
            self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))
            self.assertFalse(runtime.apply(path, 7200, marker))
            self.assertTrue(marker.exists(), 'only successful service restart may clear pending marker')

    def test_renderer_uses_tcg_deadline_and_configurable_vm_count(self):
        import os
        import subprocess
        environment = dict(os.environ, LAB_ACCELERATOR='tcg', LAB_BACKEND='vm',
                           LAB_NODE_COUNT='4', LAB_HOST_IP='192.0.2.10', LAB_DNS_SERVER='192.0.2.53',
                           ADMIN_PASSWORD='example', DATABASE_PASSWORD='example',
                           RABBIT_PASSWORD='example', SERVICE_PASSWORD='example')
        environment.pop('LAB_DEPLOY_TIMEOUT', None)
        output = subprocess.check_output(['bash', str(Path(__file__).resolve().parents[1] / 'guest/configure.sh')],
                                         text=True, env=environment)
        self.assertIn('IRONIC_VM_COUNT=4', output)
        self.assertIn('IRONIC_CALLBACK_TIMEOUT=7200', output)
        self.assertNotIn('build_timeout=', output)
        self.assertNotIn('IRONIC_EXTRA_PXE_PARAMS=', output)
        environment['LAB_NODE_MEMORY'] = '2048'
        output = subprocess.check_output(['bash', str(Path(__file__).resolve().parents[1] / 'guest/configure.sh')],
                                         text=True, env=environment)
        self.assertIn('IRONIC_EXTRA_PXE_PARAMS=rootfstype=ramfs', output)
