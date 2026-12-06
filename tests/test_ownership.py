"""Fresh-create and replacement-instance safety without starting any VM."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('host', ROOT / 'scripts/lab.py')
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


class OwnershipTests(unittest.TestCase):
    def test_fresh_create_requires_no_vz_identifier_and_recovers_only_original_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = {'dir': tmp, 'config': host.vm_config('vm', 4, 16, 'auto', 'random-token')}
            pending = {'schema': 2, 'creation_token': 'random-token'}
            owned = host.recover_creation(pending, instance)
            host.verify_owner(owned, instance)
            # A first start may create the VZ file and mutate directory timestamps.
            (Path(tmp) / 'vz-identifier').write_text('created on first boot')
            host.verify_owner(owned, instance)
            with self.assertRaisesRegex(ValueError, 'does not match'):
                host.recover_creation(dict(pending, creation_token='other'), instance)
            with self.assertRaisesRegex(ValueError, 'unverified'):
                host.verify_owner(pending, instance)

    def test_replacement_directory_cannot_inherit_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / 'original'
            old.mkdir()
            instance = {'dir': str(old)}
            saved = {'ownership': host.instance_identity(instance, directory_only=True)}
            old.rename(Path(tmp) / 'retained')
            old.mkdir()
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                host.verify_owner(saved, instance)

    def test_legacy_vz_identity_remains_compatible_and_detects_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'vz-identifier'
            path.write_text('original')
            instance = {'dir': tmp}
            saved = {'ownership': host.instance_identity(instance)}
            host.verify_owner(saved, instance)
            path.write_text('replacement')
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                host.verify_owner(saved, instance)

    def test_tcg_default_deadline_and_node_count_are_exported(self):
        self.assertEqual(host.cloud_environment({'accelerator': 'tcg', 'node_count': 5}), {
            'LAB_ACCELERATOR': 'tcg', 'LAB_NODE_COUNT': '5', 'LAB_DEPLOY_TIMEOUT': '7200'})
        self.assertEqual(host.cloud_environment({'accelerator': 'auto', 'deploy_timeout': 6200})['LAB_DEPLOY_TIMEOUT'], '6200')

    def test_vm_budget_uses_configured_node_count(self):
        requested = {'backend': 'vm', 'memory': 16, 'node_memory': 4096,
                     'node_count': 3, 'accelerator': 'tcg'}
        with patch.object(host.platform, 'system', return_value='Darwin'), \
             patch.object(host.platform, 'machine', return_value='arm64'), \
             patch.object(host, 'run') as run:
            run.return_value.stdout = str(32 * 2**30)
            with self.assertRaisesRegex(ValueError, 'configured backing nodes'):
                host.preflight([], requested, 'ironic-vm')

    def test_backend_lock_rejects_concurrent_snapshot_before_state_can_change(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.object(host, 'STATE', Path(tmp)), \
             patch.object(host, '_main') as action:
            with (Path(tmp) / 'vm.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SystemExit):
                    host.main(['up', '--backend', 'vm'])
            action.assert_not_called()
            host.main(['up', '--backend', 'vm'])
            action.assert_called_once()

    def test_inspection_and_interactive_commands_do_not_take_lifecycle_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.object(host, 'STATE', Path(tmp)), \
             patch.object(host, '_main') as action:
            with (Path(tmp) / 'vm.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for command in ('shell', 'openstack', 'credentials', 'logs', 'boot-check'):
                    host.main([command, '--backend', 'vm'])
            self.assertEqual(action.call_count, 5)
