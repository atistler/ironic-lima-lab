"""Contracts for acceptance inputs and evidence; no cloud required."""
import importlib.util
import json
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

PATH = Path(__file__).parents[1] / 'guest' / 'acceptance.py'


class AcceptanceTests(unittest.TestCase):
    def load(self):
        self.assertTrue(PATH.exists(), 'additional acceptance implementation is missing')
        spec = importlib.util.spec_from_file_location('acceptance', PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_login_uses_password_form_and_preserves_hidden_and_selected_fields(self):
        mod = self.load()
        html = '''<form action="/search"><input name="q"></form>
        <form action="/auth/login/?next=%2Fdashboard%2F" method="post">
        <input type="hidden" name="csrfmiddlewaretoken" value="token&amp;value">
        <input name="username"><input name="password" type="password">
        <input name="domain" value="Default">
        <select name="region"><option value="wrong">other</option>
        <option selected value="http://identity/v3">local</option></select></form>'''
        action, fields = mod.login_form(html, 'http://127.0.0.1/dashboard/auth/login/')
        self.assertEqual(action, 'http://127.0.0.1/auth/login/?next=%2Fdashboard%2F')
        self.assertEqual(fields['csrfmiddlewaretoken'], 'token&value')
        self.assertEqual(fields['region'], 'http://identity/v3')
        self.assertEqual(fields['domain'], 'Default')
        self.assertNotIn('q', fields)

    def test_login_rejects_missing_csrf_and_cross_origin_form_action(self):
        mod = self.load()
        for html in ['<form><input type="password" name="password"></form>',
                     '<form action="http://other/auth"><input name="csrfmiddlewaretoken" value="token"><input type="password" name="password"></form>']:
            with self.assertRaises(ValueError):
                mod.login_form(html, 'http://127.0.0.1/dashboard/')

    def test_alive_checks_do_not_treat_down_markers_as_truthy(self):
        mod = self.load()
        for value in [True, ':-)', 'True', 'UP']:
            self.assertTrue(mod.is_alive(value))
        for value in [False, 'XXX', 'False', 'down', '', None]:
            self.assertFalse(mod.is_alive(value))

    def test_neutron_heartbeat_recovers_and_each_probe_saves_current_evidence(self):
        mod = self.load()
        kinds = ['Open vSwitch agent', 'L3 agent', 'DHCP agent', 'Metadata agent']
        healthy = [{'Agent Type': kind, 'Alive': ':-)', 'State': 'UP'} for kind in kinds]
        stale = [{**healthy[0], 'Alive': 'XXX'}, *healthy[1:]]
        now = [0]
        cloud = Mock()
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            evidence = directory / 'neutron-agents.json'
            def sleep(seconds):
                self.assertEqual(json.loads(evidence.read_text()), stale)
                now[0] += seconds
            cloud.osc.side_effect = [stale, healthy]
            with patch.dict('os.environ', {'LAB_NEUTRON_AGENT_TIMEOUT': '5'}), \
                    patch.object(mod.time, 'monotonic', side_effect=lambda: now[0]), \
                    patch.object(mod.time, 'sleep', side_effect=sleep):
                mod.wait_neutron_agents(cloud, directory)
            self.assertEqual(json.loads(evidence.read_text()), healthy)
            self.assertEqual([call.kwargs['timeout'] for call in cloud.osc.call_args_list], [5, 2])

    def test_permanently_down_or_disabled_agents_fail_at_deadline(self):
        mod = self.load()
        agents = [{'agent_type': 'Open vSwitch agent', 'alive': False, 'admin_state_up': True},
                  {'agent_type': 'L3 agent', 'alive': True, 'admin_state_up': False},
                  {'agent_type': 'Metadata agent', 'alive': True, 'is_admin_state_up': True},
                  {'agent_type': 'DHCP agent', 'alive': True, 'admin_state_up': True}]
        now = [0]
        def sleep(seconds):
            now[0] += seconds
        cloud = Mock()
        cloud.osc.return_value = agents
        with TemporaryDirectory() as temporary, patch.dict('os.environ', {'LAB_NEUTRON_AGENT_TIMEOUT': '4'}), \
                patch.object(mod.time, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(mod.time, 'sleep', side_effect=sleep):
            directory = Path(temporary)
            with self.assertRaisesRegex(TimeoutError, '4s.*L3 agent.*Open vSwitch agent'):
                mod.wait_neutron_agents(cloud, directory)
            self.assertEqual(json.loads((directory / 'neutron-agents.json').read_text()), agents)
        self.assertEqual(now[0], 4)
        self.assertEqual([call.kwargs['timeout'] for call in cloud.osc.call_args_list], [4, 1])

    def test_ovn_registration_fails_on_first_snapshot_even_while_ovs_is_missing(self):
        mod = self.load()
        cloud = Mock()
        cloud.osc.return_value = [{'Agent Type': 'OVN Controller agent', 'Alive': True, 'State': 'UP'}]
        with TemporaryDirectory() as temporary, patch.object(mod.time, 'sleep') as sleep:
            directory = Path(temporary)
            with self.assertRaisesRegex(AssertionError, 'Unexpected OVN'):
                mod.wait_neutron_agents(cloud, directory)
            self.assertEqual(json.loads((directory / 'neutron-agents.json').read_text()), cloud.osc.return_value)
        cloud.osc.assert_called_once()
        sleep.assert_not_called()

    def test_active_state_alone_is_not_ipa_or_image_write_evidence(self):
        mod = self.load()
        self.assertEqual(mod.deployment_evidence('Node abc became active'), {'ipa_callback': False, 'image_write': False})
        evidence = mod.deployment_evidence('Heartbeat from node abc\nCommand deploy.deploy completed for node abc')
        self.assertEqual(evidence, {'ipa_callback': True, 'image_write': True})
        self.assertFalse(mod.deployment_evidence('Executing deploy.deploy for node abc')['image_write'])

    def test_addresses_accept_actual_osc_dict_and_legacy_string(self):
        mod = self.load()
        self.assertEqual(mod.server_addresses({'private': ['10.0.0.5'], 'public': ['172.24.4.4']}, 'private'), ['10.0.0.5'])
        self.assertEqual(mod.server_addresses('private=10.0.0.5, 10.0.0.6; public=172.24.4.4', 'private'), ['10.0.0.5', '10.0.0.6'])
        self.assertEqual(mod.server_addresses('private=10.0.0.5; public=172.24.4.4', 'public'), ['172.24.4.4'])
        self.assertEqual(mod.server_addresses('private=not-an-ip', 'private'), [])

    def test_vm_boot_checks_both_profiles_each_cycle_with_distinct_evidence(self):
        mod = self.load()
        cloud = SimpleNamespace(backend='vm', osc=Mock())
        with TemporaryDirectory() as temporary, patch.object(mod, 'neutron', return_value=['qrouter-test']), \
                patch.object(mod, 'execute'), patch.object(mod, 'vm_cycle') as cycle:
            mod.vm_boot(cloud, object(), Path(temporary), 2)
            self.assertEqual([call.args[2] for call in cycle.call_args_list],
                             ['a100', 'h100', 'a100', 'h100'])
            self.assertEqual(len({call.args[3] for call in cycle.call_args_list}), 4)
            directories = [call.args[6] for call in cycle.call_args_list]
            self.assertEqual(len(set(directories)), 4)
            self.assertTrue(all(path.is_dir() for path in directories))
        self.assertEqual(cloud.osc.call_args.args[:2], ('keypair', 'delete'))

    def test_single_profile_override_and_failure_always_delete_keypair(self):
        mod = self.load()
        cloud = SimpleNamespace(backend='vm', osc=Mock())
        with TemporaryDirectory() as temporary, patch.object(mod, 'neutron', return_value=[]), \
                patch.object(mod, 'execute'), patch.object(mod, 'vm_cycle', side_effect=RuntimeError('login failed')) as cycle:
            with self.assertRaisesRegex(RuntimeError, 'login failed'):
                mod.vm_boot(cloud, object(), Path(temporary), 2, profiles=('h100',))
            self.assertEqual(cycle.call_args.args[2], 'h100')
        created = cloud.osc.call_args_list[0].args[2]
        cloud.osc.assert_called_with('keypair', 'delete', created, output=False)

    def test_positive_cycle_waits_for_placement_capacity_before_create(self):
        mod = self.load()
        available = {'allocation_requests': [{'allocations': {'node': {}}}]}
        cloud = SimpleNamespace(candidates=Mock(side_effect=[{'allocation_requests': []}, available]),
                                create=Mock(side_effect=RuntimeError('stop after readiness')))
        def poll(observe, accept, *, timeout):
            self.assertEqual(timeout, 180)
            self.assertFalse(accept(observe()))
            cloud.create.assert_not_called()
            value = observe()
            self.assertTrue(accept(value))
            return value
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, 'stop after readiness'):
                mod.vm_cycle(cloud, SimpleNamespace(poll=poll), 'h100', 'server', 'key',
                             directory / 'key', directory, [])
            self.assertEqual(json.loads((directory / 'placement-before-create.json').read_text()), available)
        self.assertEqual(cloud.candidates.call_count, 2)
        cloud.candidates.assert_called_with('h100')
        cloud.create.assert_called_once_with('h100', 'server', extra=['--key-name', 'key'])

    def test_positive_cycle_records_missing_capacity_and_does_not_create_on_timeout(self):
        mod = self.load()
        empty = {'allocation_requests': []}
        cloud = SimpleNamespace(candidates=Mock(return_value=empty), create=Mock())
        def poll(observe, accept, *, timeout):
            self.assertEqual(timeout, 180)
            self.assertFalse(accept(observe()))
            raise TimeoutError('capacity unavailable')
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with self.assertRaisesRegex(TimeoutError, 'capacity unavailable'):
                mod.vm_cycle(cloud, SimpleNamespace(poll=poll), 'a100', 'server', 'key',
                             directory / 'key', directory, [])
            self.assertEqual(json.loads((directory / 'placement-before-create.json').read_text()), empty)
        cloud.create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
