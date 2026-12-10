import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('guest.tuning', Path(__file__).resolve().parents[1] / 'guest/tune-services.py')
tuning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tuning)


class ServiceTuningTests(unittest.TestCase):
    def test_preserves_comments_unrelated_options_and_other_sections(self):
        before = '# keep\n[DEFAULT]\nrpc_workers=1\nrpc_state_report_workers=1\n[database]\nmax_pool_size=3\n'
        after = tuning.set_options(before, 'DEFAULT', {'rpc_state_report_workers': '0'})
        self.assertEqual(after, before.replace('rpc_state_report_workers=1', 'rpc_state_report_workers = 0'))
        self.assertEqual(tuning.set_options(after, 'DEFAULT', {'rpc_state_report_workers': '0'}), after)

    def test_mysql_main_options_override_include_and_plan_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mysql = root / 'etc/mysql/my.cnf'
            mysql.parent.mkdir(parents=True)
            mysql.write_text('!includedir /etc/mysql/conf.d/\n[mysqld]\nmax_connections=1024\ninnodb_buffer_pool_size=16M\n')
            neutron = root / 'etc/neutron/neutron.conf'
            neutron.parent.mkdir(parents=True)
            neutron.write_text('[DEFAULT]\nrpc_workers=1\nrpc_state_report_workers=1\n')
            unit = root / 'etc/systemd/system/devstack@redfish-emulator.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Service]\nExecStart=gunicorn app --workers 2 --threads 2 --timeout 90\n')
            changes = tuning.plan(root)
            for path, value in changes.items():
                tuning.atomic_write(path, value)
            self.assertEqual(tuning.plan(root), {})
            self.assertIn('innodb_buffer_pool_size=16M', mysql.read_text())
            self.assertIn('performance_schema = OFF', mysql.read_text())
            self.assertIn('max_connections = 256', mysql.read_text())
            self.assertIn('--workers 1 --threads 2', unit.read_text())
            self.assertIn('rpc_workers=1', neutron.read_text())

    def test_atomic_write_retains_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config'
            path.write_text('before')
            path.chmod(0o640)
            tuning.atomic_write(path, 'after')
            self.assertEqual(path.read_text(), 'after')
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
