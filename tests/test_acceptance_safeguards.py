"""Regression checks for authenticated service requests and owned lab resources."""
from email.message import Message
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.request
import urllib.response


def load(name):
    path = Path(__file__).resolve().parents[1] / 'guest' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


acceptance = load('acceptance')
persistence = load('persistence-check')
lab = load('lab-openstack')


def immediate(observe, accept, **kwargs):
    value = observe()
    if not accept(value):
        raise AssertionError(f'unexpected observation {value}')
    return value


class ServiceRedirectTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        seen = self.requests

        class RedirectService(urllib.request.HTTPHandler):
            def http_open(self, request):
                seen.append(request)
                headers = Message()
                headers['Location'] = 'http://elsewhere.test/'
                result = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
                result.msg = 'Moved'
                return result

        build = urllib.request.build_opener
        mock_open = patch.object(urllib.request, 'build_opener', side_effect=lambda *handlers:
                                 build(urllib.request.ProxyHandler({}), RedirectService(), *handlers))
        mock_open.start()
        self.addCleanup(mock_open.stop)

    def test_horizon_refuses_redirect_before_reading_admin_password(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(acceptance, 'admin_password') as password:
            with self.assertRaisesRegex(ValueError, 'cross-origin'):
                acceptance.horizon(Path(directory))
            password.assert_not_called()
        self.assertEqual(len(self.requests), 1)

    def test_placement_token_stays_on_the_catalog_endpoint(self):
        cloud = lab.Cloud('fake')
        cloud._placement = ('http://placement.test', 'test-token')
        with self.assertRaisesRegex(ValueError, 'cross-origin'):
            cloud.placement('/resource_providers')
        self.assertEqual([request.full_url for request in self.requests],
                         ['http://placement.test/resource_providers'])
        self.assertEqual(self.requests[0].get_header('X-auth-token'), 'test-token')

    def test_same_origin_redirect_accepts_equivalent_default_port(self):
        redirect = lab.SameOriginRedirects()
        request = urllib.request.Request('http://dashboard.test:80/')
        redirected = redirect.redirect_request(request, None, 302, 'Found', {}, 'http://dashboard.test/login/')
        self.assertEqual(redirected.full_url, 'http://dashboard.test/login/')


class PersistenceOwnershipTests(unittest.TestCase):
    def test_failed_key_generation_preserves_existing_sibling_keypair(self):
        cloud = Mock(backend='vm')
        cloud.osc.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            record_path = Path(directory) / 'trial.json'
            sibling_keys = [record_path.with_suffix('.key'), record_path.with_suffix('.key.pub')]
            for key in sibling_keys:
                key.write_text('existing')

            def interrupted(args):
                key = Path(args[-1])
                self.assertEqual(key.parent.stat().st_mode & 0o777, 0o700)
                key.write_text('partial owned key')
                raise RuntimeError('interrupted key generation')

            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                persistence.prepare(cloud, lab, SimpleNamespace(execute=interrupted), record_path)
            record = json.loads(record_path.read_text())
            persistence.cleanup(cloud, lab, record_path, record)
            self.assertFalse(Path(record['key_directory']).exists())
            self.assertEqual([key.read_text() for key in sibling_keys], ['existing', 'existing'])

    def test_partial_legacy_record_preserves_key_with_unproven_ownership(self):
        cloud = Mock()
        cloud.osc.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'trial.json'
            key = path.with_suffix('.key')
            key.write_text('preexisting')
            record = {'keypair_name': 'lab-persist-legacy', 'key_path': str(key)}
            persistence.save(path, record)
            persistence.cleanup(cloud, lab, path, record)
            self.assertEqual(key.read_text(), 'preexisting')

    def test_concurrent_prepare_cannot_replace_an_existing_record(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'trial.json'
            persistence.save(path, {'name': 'original'}, create=True)
            with self.assertRaises(FileExistsError):
                persistence.save(path, {'name': 'other'}, create=True)
            self.assertEqual(json.loads(path.read_text())['name'], 'original')

    def test_prepare_waits_for_positive_capacity_before_creating_a_server(self):
        cloud = Mock(backend='fake')
        cloud.osc.side_effect = [{'id': 'image'}, {'id': 'volume'}, {'status': 'available'}]
        cloud.wait_candidates.side_effect = TimeoutError('no capacity yet')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'trial.json'
            with self.assertRaisesRegex(TimeoutError, 'no capacity'):
                persistence.prepare(cloud, SimpleNamespace(poll=immediate), None, path)
            record = json.loads(path.read_text())
            self.assertEqual(record['volume'], 'volume')
            self.assertNotIn('server_name', record)
        cloud.wait_candidates.assert_called_once_with('cpu')
        cloud.create.assert_not_called()

    def test_ironic_failure_cannot_skip_known_nova_server_deletion(self):
        cloud = Mock(unsafe=True)
        cloud.candidates.return_value = {'allocation_requests': [{}]}
        cloud.create.return_value = 'owned'
        cloud.assert_active.side_effect = RuntimeError('build failed')
        cloud.node_list.side_effect = RuntimeError('Ironic unavailable')
        cloud.placement.return_value = {'allocations': {}}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, 'Ironic unavailable'):
                acceptance.vm_cycle(cloud, SimpleNamespace(poll=immediate), 'a100', 'name',
                                    'keypair', Path(directory) / 'key', Path(directory), [])
        cloud.osc.assert_called_once_with('server', 'delete', 'owned', '--wait', output=False)
        cloud.placement.assert_called_once_with('/allocations/owned')

    def test_persistence_retains_recovered_id_if_ironic_lookup_fails_during_cleanup(self):
        cloud = Mock()
        cloud.osc.side_effect = [[{'Name': 'lab-persist-trial', 'ID': 'owned'}], '']
        cloud.node_list.side_effect = RuntimeError('Ironic unavailable')
        record = {'server_name': 'lab-persist-trial'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            persistence.save(path, record)
            with self.assertRaisesRegex(RuntimeError, 'Ironic unavailable'):
                persistence.cleanup(cloud, SimpleNamespace(poll=immediate), path, record)
            self.assertEqual(json.loads(path.read_text())['server'], 'owned')
        cloud.osc.assert_any_call('server', 'delete', 'owned', '--wait', output=False)


if __name__ == '__main__':
    unittest.main()
