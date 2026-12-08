"""Seed ownership and scheduler regression checks without a live cloud."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


def load():
    spec = importlib.util.spec_from_file_location('cloud_review', Path(__file__).parents[1] / 'guest/lab-openstack.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReviewTests(unittest.TestCase):
    def test_trait_update_preserves_non_lab_traits_and_removes_only_obsolete_gpu_traits(self):
        mod = load()
        commands = mod.trait_commands('node', 'a100', ['CUSTOM_SITE_WEST', 'HW_CPU_X86_AVX', 'CUSTOM_GPU_OTHER', 'CUSTOM_GPU_H100'])
        self.assertEqual(commands[0], ['baremetal', 'node', 'trait', 'remove', 'node', 'CUSTOM_GPU_H100'])
        self.assertEqual(set(commands[1][5:]), set(mod.PROFILES['a100']))
        self.assertNotIn('--all', str(commands))
        self.assertEqual(mod.trait_commands('node', 'cpu', ['CUSTOM_SITE_WEST']), [])

    def test_vm_node_count_cycles_gpu_profiles(self):
        mod = load()
        with patch.dict(os.environ, {'LAB_NODE_COUNT': '5'}):
            self.assertEqual([profile for _, profile in mod.nodes('vm')],
                             ['a100', 'h100', 'mi350p', 'a100', 'h100'])
            self.assertEqual(len(mod.nodes('fake')), 8)
        with patch.dict(os.environ, {'LAB_NODE_COUNT': '1'}):
            with self.assertRaisesRegex(ValueError, 'at least 2'):
                mod.nodes('vm')

    def test_guest_vm_deadline_uses_accelerator_default_or_explicit_override(self):
        mod = load()
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(mod.Cloud('vm').timeout, 2400)
            os.environ['LAB_ACCELERATOR'] = 'tcg'
            self.assertEqual(mod.Cloud('vm').timeout, 7200)
            os.environ['LAB_DEPLOY_TIMEOUT'] = '3600'
            self.assertEqual(mod.Cloud('vm').timeout, 3600)

    def test_stack_shell_loads_saved_runtime_and_preserves_explicit_values(self):
        cloud_script = Path(__file__).parents[1] / 'guest/cloud.sh'
        with tempfile.TemporaryDirectory() as directory:
            environment = {'PATH': os.defpath, 'LAB_STATE_DIR': directory, 'LAB_NODE_COUNT': '6'}
            command = ['bash', '-eu', '-c', '. "$1"; exec env', 'bash', str(cloud_script)]
            def shell_env():
                result = subprocess.run(command, env=environment, capture_output=True, check=True, text=True)
                return dict(line.split('=', 1) for line in result.stdout.splitlines())
            self.assertNotIn('LAB_DEPLOY_TIMEOUT', shell_env())
            (Path(directory) / 'runtime.env').write_text(
                'LAB_ACCELERATOR=tcg\nLAB_NODE_COUNT=4\nLAB_DEPLOY_TIMEOUT=6400\n')
            saved = shell_env()
            self.assertEqual(saved['LAB_ACCELERATOR'], 'tcg')
            self.assertEqual(saved['LAB_NODE_COUNT'], '6')
            self.assertEqual(saved['LAB_DEPLOY_TIMEOUT'], '6400')

    def hold_cloud(self, mod, *, maintenance=False, reason=None):
        cloud = mod.Cloud('fake')
        node = {'uuid': 'node', 'provision_state': 'available',
                'maintenance': maintenance, 'maintenance_reason': reason}
        cloud.node = Mock(side_effect=lambda identifier: dict(node))
        def osc(*args, **kwargs):
            if args[:4] == ('baremetal', 'node', 'maintenance', 'set'):
                node.update(maintenance=True, maintenance_reason=args[args.index('--reason') + 1])
            elif args[:4] == ('baremetal', 'node', 'maintenance', 'unset'):
                node.update(maintenance=False, maintenance_reason=None)
            else:
                raise AssertionError(args)
        cloud.osc = Mock(side_effect=osc)
        return cloud, node

    def test_maintenance_hold_rereads_state_and_refuses_concurrent_deployment(self):
        mod = load()
        cloud, node = self.hold_cloud(mod)
        original = cloud.osc.side_effect
        def claimed(*args, **kwargs):
            original(*args, **kwargs)
            if args[3] == 'set':
                node['provision_state'] = 'deploying'
        cloud.osc.side_effect = claimed
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LAB_STATE_DIR': directory}):
            with self.assertRaisesRegex(RuntimeError, 'refusing'):
                with cloud.seed_hold('node'):
                    self.fail('must not mutate a node that was claimed before maintenance')
            self.assertFalse(node['maintenance'])
            self.assertFalse(cloud.seed_hold_path('node').exists())
        self.assertEqual(cloud.osc.call_args_list[0].args[:4], ('baremetal', 'node', 'maintenance', 'set'))
        self.assertEqual(cloud.osc.call_args_list[-1].args[:4], ('baremetal', 'node', 'maintenance', 'unset'))

    def test_failed_mutation_retains_proven_hold_and_next_success_resumes_it(self):
        mod = load()
        cloud, node = self.hold_cloud(mod)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LAB_STATE_DIR': directory}):
            with self.assertRaisesRegex(RuntimeError, 'trait add failed'):
                with cloud.seed_hold('node'):
                    raise RuntimeError('trait add failed')
            self.assertTrue(node['maintenance'])
            marker = cloud.seed_hold_path('node')
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(marker.read_text()), {'node': 'node', 'reason': node['maintenance_reason']})
            with cloud.seed_hold('node'):
                self.assertTrue(node['maintenance'])
            self.assertFalse(node['maintenance'])
            self.assertFalse(marker.exists())
            self.assertEqual([call.args[3] for call in cloud.osc.call_args_list], ['set', 'unset'])

    def test_seed_releases_owned_hold_after_profile_finished_before_failure(self):
        mod = load()
        cloud, first = self.hold_cloud(mod)
        first.update(name='lima-vm-1', resource_class='baremetal', traits=mod.PROFILES['a100'], automated_clean=False)
        second = {**first, 'uuid': 'other', 'name': 'lima-vm-2', 'traits': mod.PROFILES['h100']}
        cloud.backend = 'vm'
        cloud.node = Mock(side_effect=lambda identifier: dict(first if identifier == 'node' else second))
        cloud.node_list = Mock(side_effect=lambda: [dict(first), dict(second)])
        cloud.seed_flavors = Mock()
        cloud.provider_ready = Mock(return_value=True)
        cloud.discover_hosts = Mock()
        # UUID order is deterministic in seed: 'node' sorts before 'other'.
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LAB_STATE_DIR': directory, 'LAB_NODE_COUNT': '2'}):
            with self.assertRaisesRegex(RuntimeError, 'post-profile failure'):
                with cloud.seed_hold('node'):
                    raise RuntimeError('post-profile failure')
            self.assertTrue(first['maintenance'])
            cloud.seed()
            self.assertFalse(first['maintenance'])
            self.assertFalse(cloud.seed_hold_path('node').exists())
            self.assertFalse(second['maintenance'])

    def test_seed_hold_refuses_operator_maintenance_even_with_stale_proof(self):
        mod = load()
        cloud, node = self.hold_cloud(mod, maintenance=True, reason='operator diagnostic hold')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LAB_STATE_DIR': directory}):
            marker = cloud.seed_hold_path('node')
            marker.write_text(json.dumps({'node': 'node', 'reason': 'ironic-lab seed old-proof'}))
            with self.assertRaisesRegex(RuntimeError, 'maintenance'):
                with cloud.seed_hold('node'):
                    self.fail('seed must not mutate a node under an operator hold')
            self.assertTrue(node['maintenance'])
            self.assertEqual(node['maintenance_reason'], 'operator diagnostic hold')
            self.assertTrue(marker.exists())
        cloud.osc.assert_not_called()

    def test_seed_skips_operator_held_nodes_and_their_unavailable_capacity(self):
        mod = load()
        for backend in ('fake', 'vm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory, patch.dict(
                    os.environ, {'LAB_STATE_DIR': directory, 'LAB_NODE_COUNT': '3'}):
                cloud = mod.Cloud(backend)
                inventory = {}
                for index, (name, profile) in enumerate(mod.nodes(backend)):
                    identifier = str(index)
                    inventory[identifier] = {
                        'uuid': identifier, 'name': name, 'traits': mod.PROFILES[profile],
                        'resource_class': 'baremetal', 'automated_clean': False,
                        'provision_state': 'available', 'instance_uuid': None,
                        'maintenance': True, 'maintenance_reason': 'operator troubleshooting'}
                # Preserve mismatched profiles and fake port/power on matching held nodes.
                inventory['0']['resource_class'] = 'custom'
                if backend == 'vm':
                    inventory['0']['name'] = 'original-devstack-node'
                # A separate matching active node still has its provider checked.
                inventory['2'].update(maintenance=False, provision_state='active', instance_uuid='server')
                cloud.node = Mock(side_effect=lambda identifier: dict(inventory[identifier]))
                cloud.node_list = Mock(side_effect=lambda: list(inventory.values()))
                cloud.osc = Mock(side_effect=AssertionError('seed attempted to change an operator-held node'))
                cloud.ensure_fake_port = Mock()
                cloud.ensure_fake_power_off = Mock()
                cloud.seed_flavors = Mock()
                cloud.provider_ready = Mock(return_value=True)
                cloud.discover_hosts = Mock()
                cloud.seed()
                cloud.osc.assert_not_called()
                cloud.ensure_fake_port.assert_not_called()
                cloud.ensure_fake_power_off.assert_not_called()
                cloud.provider_ready.assert_called_once_with('2', mod.nodes(backend)[2][1], idle=False)
                cloud.discover_hosts.assert_called_once()

    def flavor_cloud(self, mod, fail_set=False):
        cloud = mod.Cloud('fake')
        values = {}
        def osc(*args, **kwargs):
            if args[:2] == ('trait', 'create'):
                return ''
            if args[:2] == ('flavor', 'list'):
                return [{'Name': value['name'], 'ID': key} for key, value in values.items()]
            if args[:2] == ('flavor', 'create'):
                identifier = args[args.index('--id') + 1]
                values[identifier] = {'id': identifier, 'name': args[2], 'ram': 512, 'vcpus': 1, 'disk': 1, 'properties': {}}
                return values[identifier]
            if args[:2] == ('flavor', 'show'):
                return next(value for key, value in values.items() if args[2] in (key, value['name']))
            if args[:2] == ('flavor', 'set'):
                if cloud.fail_set:
                    cloud.fail_set = False
                    raise RuntimeError('extra specs failed after flavor create')
                for index, arg in enumerate(args):
                    if arg == '--property':
                        key, value = args[index + 1].split('=', 1)
                        values[args[2]]['properties'][key] = value
                return ''
            raise AssertionError(args)
        cloud.fail_set = fail_set
        cloud.osc = Mock(side_effect=osc)
        return cloud, values

    def test_owned_flavor_partial_create_is_recovered_but_foreign_partial_is_refused(self):
        mod = load()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LAB_STATE_DIR': directory}):
            cloud, values = self.flavor_cloud(mod, fail_set=True)
            with self.assertRaisesRegex(RuntimeError, 'extra specs failed'):
                cloud.seed_flavors()
            identifier = next(iter(values))
            journal = Path(directory) / 'flavor-ownership.json'
            self.assertEqual(json.loads(journal.read_text())['lab-cpu'], identifier)
            self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
            cloud.seed_flavors()
            self.assertEqual(len(values), len(mod.PROFILES))
            registered = {call.args[2] for call in cloud.osc.call_args_list
                          if call.args[:2] == ('trait', 'create')}
            self.assertEqual(registered, mod.LAB_TRAITS)
            self.assertEqual(values[identifier]['properties'], mod.flavor_properties('cpu'))
            values[identifier]['properties'] = {}
            journal.write_text('{}')
            with self.assertRaisesRegex(RuntimeError, 'refusing to overwrite'):
                cloud.seed_flavors()
            self.assertEqual(values[identifier]['properties'], {})

    def test_lost_create_response_recovers_only_one_exact_name(self):
        mod = load()
        for recovered in ([{'ID': 'ours', 'Name': 'check'}, {'ID': 'other', 'Name': 'check-suffix'}],
                          [{'ID': 'one', 'Name': 'check'}, {'ID': 'two', 'Name': 'check'}]):
            cloud = mod.Cloud('fake')
            cloud.boot_image = Mock(return_value='image')
            cloud.osc = Mock(side_effect=[[], subprocess.TimeoutExpired('openstack', 240), recovered])
            if len(recovered) == 2 and recovered[1]['Name'] == 'check':
                with self.assertRaisesRegex(RuntimeError, 'ambiguous'):
                    cloud.create('a100', 'check')
            else:
                self.assertEqual(cloud.create('a100', 'check'), 'ours')

    def test_create_refuses_preexisting_exact_name(self):
        mod = load()
        cloud = mod.Cloud('fake')
        cloud.boot_image = Mock(return_value='image')
        cloud.osc = Mock(return_value=[{'ID': 'foreign', 'Name': 'check'}])
        with self.assertRaisesRegex(RuntimeError, 'refusing to adopt'):
            cloud.create('a100', 'check')
        self.assertEqual(cloud.osc.call_count, 1)

    def test_negative_result_must_have_no_allocations_before_deletion(self):
        mod = load()
        cloud = mod.Cloud('fake')
        cloud.server_done = Mock(return_value={'status': 'ERROR', 'fault': {'message': 'NoValidHost'}})
        cloud.placement = Mock(return_value={'allocations': {'node': {'resources': {'CUSTOM_BAREMETAL': 1}}}})
        with self.assertRaisesRegex(AssertionError, 'retained allocations'):
            cloud.assert_no_host('server')
        cloud.placement.assert_called_once_with('/allocations/server')

    def test_verify_waits_only_before_positive_requests(self):
        mod = load()
        cloud = mod.Cloud('vm')
        events = []
        cloud.wait_candidates = lambda profile: events.append(('ready', profile))
        cloud.create = lambda profile, name: events.append(('create', profile, name)) or name
        cloud.assert_active = Mock(return_value='node')
        cloud.assert_no_host = Mock()
        cloud.osc = Mock()
        cloud.placement = Mock(return_value={'allocations': {}})
        cloud.node = Mock(return_value={'provision_state': 'available'})
        cloud.verify()
        self.assertEqual([event[:2] for event in events],
                         [('ready', 'a100'), ('create', 'a100'), ('create', 'a100'),
                          ('ready', 'h100'), ('create', 'h100'), ('create', 'h100'), ('create', 'impossible')])

    def test_five_node_verify_exhausts_each_gpu_profile(self):
        mod = load()
        cloud = mod.Cloud('vm')
        created = []
        cloud.wait_candidates = Mock()
        cloud.create = lambda profile, name: created.append((profile, name)) or name
        cloud.assert_active = Mock(return_value='node')
        cloud.assert_no_host = Mock()
        cloud.osc = Mock()
        cloud.placement = Mock(return_value={'allocations': {}})
        cloud.node = Mock(return_value={'provision_state': 'available'})
        with patch.dict(os.environ, {'LAB_NODE_COUNT': '5'}):
            cloud.verify()
        self.assertEqual([call.args[1] for call in cloud.assert_active.call_args_list],
                         ['a100', 'a100', 'h100', 'h100', 'mi350p'])
        self.assertEqual([call.args[0] for call in cloud.wait_candidates.call_args_list],
                         ['a100', 'a100', 'h100', 'h100', 'mi350p'])
        self.assertEqual([profile for profile, _ in created],
                         ['a100', 'a100', 'a100', 'h100', 'h100', 'h100', 'mi350p', 'mi350p', 'impossible'])
        self.assertEqual(len(cloud.assert_no_host.call_args_list), 4)
        self.assertTrue(all('exhausted' in call.args[0] for call in cloud.assert_no_host.call_args_list[:3]))


if __name__ == '__main__':
    unittest.main()
