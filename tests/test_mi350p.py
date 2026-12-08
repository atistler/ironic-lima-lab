"""MI350P scheduling semantics without GPU hardware or a live cloud."""
import importlib.util
import os
from pathlib import Path
import unittest
import tempfile
from unittest.mock import Mock, patch


def load():
    spec = importlib.util.spec_from_file_location('mi350p_cloud', Path(__file__).parents[1] / 'guest/lab-openstack.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MI350PTests(unittest.TestCase):
    def test_model_request_does_not_invent_gpu_count(self):
        mod = load()
        props = mod.flavor_properties('mi350p')
        self.assertEqual(props['trait:CUSTOM_GPU_AMD_MI350P'], 'required')
        self.assertEqual(props['resources:CUSTOM_BAREMETAL'], '1')
        self.assertEqual({key for key in props if key.startswith('trait:')},
                         {'trait:CUSTOM_GPU_AMD_MI350P'})

    def test_fake_extension_preserves_existing_six_profiles(self):
        mod = load()
        self.assertEqual([profile for _, profile in mod.nodes('fake')],
                         ['cpu', 'cpu', 'a100', 'a100', 'h100', 'h100', 'mi350p', 'mi350p'])

    def test_default_vm_layout_unchanged_and_third_node_is_amd(self):
        mod = load()
        with patch.dict(os.environ, {'LAB_NODE_COUNT': '2'}):
            self.assertEqual(mod.gpu_profiles('vm'), ('a100', 'h100'))
        with patch.dict(os.environ, {'LAB_NODE_COUNT': '3'}):
            self.assertEqual(mod.gpu_profiles('vm'), ('a100', 'h100', 'mi350p'))

    def test_candidate_query_requires_amd_model_only(self):
        mod = load()
        cloud = mod.Cloud('vm')
        cloud.placement = Mock(return_value={})
        cloud.candidates('mi350p')
        query = cloud.placement.call_args.args[0]
        self.assertIn('required=CUSTOM_GPU_AMD_MI350P', query)
        self.assertNotIn('COUNT', query)
        self.assertNotIn('A100', query)

    def test_acceptance_cli_selects_amd_and_configured_default_profiles(self):
        spec = importlib.util.spec_from_file_location('mi350p_acceptance', Path(__file__).parents[1] / 'guest/acceptance.py')
        acceptance = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(acceptance)
        cloud_module = load()
        for extra, expected in [([], ('a100', 'h100', 'mi350p')),
                                (['--profile', 'mi350p'], ('mi350p',))]:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory, \
                    patch.dict(os.environ, {'LAB_NODE_COUNT': '3', 'LAB_EVIDENCE_DIR': directory}), \
                    patch('sys.argv', ['acceptance.py', '--backend', 'vm', 'vm-boot', *extra]), \
                    patch.object(acceptance, 'cloud_module', return_value=cloud_module), \
                    patch.object(acceptance, 'vm_boot') as boot:
                acceptance.main()
                self.assertEqual(boot.call_args.kwargs['profiles'], expected)

    def test_reseed_replaces_managed_model_preserving_operator_traits(self):
        mod = load()
        commands = mod.trait_commands('node', 'mi350p',
                                      ['CUSTOM_GPU_H100', 'CUSTOM_GPU_COUNT_8', 'CUSTOM_SITE_WEST'])
        self.assertEqual(commands, [
            ['baremetal', 'node', 'trait', 'remove', 'node', 'CUSTOM_GPU_COUNT_8', 'CUSTOM_GPU_H100'],
            ['baremetal', 'node', 'trait', 'add', 'node', 'CUSTOM_GPU_AMD_MI350P']])


if __name__ == '__main__':
    unittest.main()
