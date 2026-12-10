"""Memory sizing refuses busy nodes and rolls back incomplete updates."""
import copy
import importlib.util
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

PATH = Path(__file__).parents[1] / 'guest' / 'resize-node-memory.py'
spec = importlib.util.spec_from_file_location('resize_memory', PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FakeCommands:
    def __init__(self, names=mod.NAMES):
        self.nodes = {}
        self.xml = {}
        self.states = {}
        self.calls = []
        self.fail_property_once = False
        for index, name in enumerate(names):
            nodeid, domain = f'node-{index}', f'domain-{index}'
            self.nodes[nodeid] = {'uuid': nodeid, 'name': name, 'driver': 'redfish',
                'driver_info': {'redfish_system_id': '/redfish/v1/Systems/' + domain},
                'provision_state': 'available', 'instance_uuid': None, 'maintenance': False,
                'properties': {'memory_mb': '4096', 'cpus': '1'}}
            self.xml[domain] = f'<domain type="qemu"><name>baremetal{index}</name><uuid>{domain}</uuid><memory unit="KiB">4194304</memory><currentMemory unit="KiB">4194304</currentMemory><devices><disk><source file="/preserved.qcow2"/></disk></devices></domain>'
            self.states[domain] = 'shut off'
        self.xml['unrelated'] = '<domain>untouched</domain>'

    def osc(self, *args, output=True):
        self.calls.append(args)
        if args[:3] == ('baremetal', 'node', 'show'):
            identifier = args[3]
            return copy.deepcopy(next(value for value in self.nodes.values() if identifier in (value['uuid'], value['name'])))
        if args[:3] == ('baremetal', 'node', 'maintenance'):
            self.nodes[args[4]]['maintenance'] = args[3] == 'set'
            return ''
        if args[:3] == ('baremetal', 'node', 'set'):
            if self.fail_property_once:
                self.fail_property_once = False
                raise RuntimeError('injected OSC failure')
            self.nodes[args[3]]['properties']['memory_mb'] = args[5].split('=', 1)[1]
            return ''
        if args[:3] == ('baremetal', 'node', 'unset'):
            self.nodes[args[3]]['properties'].pop(args[5], None)
            return ''
        raise AssertionError(args)

    def virsh(self, *args):
        self.calls.append(args)
        if args[0] == 'domuuid':
            return args[1]
        if args[0] == 'dumpxml':
            return self.xml[args[1]]
        if args[0] == 'domstate':
            return self.states[args[1]]
        raise AssertionError(args)

    def define(self, xml):
        tree = ET.fromstring(xml)
        self.calls.append(('define', tree.findtext('uuid')))
        self.xml[tree.findtext('uuid')] = xml


class ResizeTests(unittest.TestCase):
    def test_three_configured_nodes_resize_and_reject_busy_third(self):
        names = ('lima-vm-1', 'lima-vm-2', 'lima-vm-3')
        commands = FakeCommands(names)
        commands.nodes['node-2']['instance_uuid'] = 'existing-server'
        before = copy.deepcopy(commands.xml)
        with self.assertRaisesRegex(RuntimeError, 'busy/associated'):
            mod.resize(commands, 2048, names)
        self.assertEqual(commands.xml, before)
        commands.nodes['node-2']['instance_uuid'] = None
        result = mod.resize(commands, 2048, names)
        self.assertEqual(len(result), 3)
        self.assertEqual(commands.nodes['node-2']['properties']['memory_mb'], '2048')
        self.assertEqual(ET.fromstring(commands.xml['domain-2']).findtext('memory'), '2048')
        self.assertEqual(commands.xml['unrelated'], '<domain>untouched</domain>')

    def test_missing_original_memory_can_be_set(self):
        commands = FakeCommands()
        for node in commands.nodes.values():
            node['properties'] = {'cpu_arch': 'aarch64', 'capabilities': 'boot_mode:uefi'}
        mod.resize(commands, 512)
        for node in commands.nodes.values():
            self.assertEqual(node['properties'], {'cpu_arch': 'aarch64',
                'capabilities': 'boot_mode:uefi', 'memory_mb': '512'})

    def test_rollback_restores_missing_memory_property_and_original_xml(self):
        commands = FakeCommands()
        del commands.nodes['node-0']['properties']['memory_mb']
        before_xml = copy.deepcopy(commands.xml)
        before_nodes = copy.deepcopy(commands.nodes)
        original = commands.osc
        failed = False
        def osc(*args, **kwargs):
            nonlocal failed
            if args[:4] == ('baremetal', 'node', 'set', 'node-1') and not failed:
                failed = True
                raise RuntimeError('injected second node failure')
            return original(*args, **kwargs)
        commands.osc = osc
        with self.assertRaisesRegex(RuntimeError, 'injected second node'):
            mod.resize(commands, 1024)
        self.assertEqual(commands.xml, before_xml)
        self.assertEqual(commands.nodes, before_nodes)
        self.assertIn(('baremetal', 'node', 'unset', 'node-0', '--property', 'memory_mb'), commands.calls)

    def test_resize_changes_only_two_domains_and_preserves_other_properties(self):
        commands = FakeCommands()
        commands.nodes['node-1']['maintenance'] = True
        result = mod.resize(commands, 1024)
        self.assertEqual(len(result), 2)
        self.assertEqual(commands.xml['unrelated'], '<domain>untouched</domain>')
        for identifier in ('domain-0', 'domain-1'):
            xml = ET.fromstring(commands.xml[identifier])
            self.assertEqual(xml.findtext('memory'), '1024')
            self.assertEqual(xml.find('currentMemory').get('unit'), 'MiB')
            self.assertEqual(xml.find('devices/disk/source').get('file'), '/preserved.qcow2')
        self.assertFalse(commands.nodes['node-0']['maintenance'])
        self.assertTrue(commands.nodes['node-1']['maintenance'])
        self.assertEqual(commands.nodes['node-0']['properties'], {'memory_mb': '1024', 'cpus': '1'})

    def test_busy_or_running_second_node_prevents_all_mutations(self):
        for change in ('active', 'associated', 'reserved', 'running'):
            with self.subTest(change=change):
                commands = FakeCommands()
                if change == 'active':
                    commands.nodes['node-1']['provision_state'] = 'active'
                if change == 'associated':
                    commands.nodes['node-1']['instance_uuid'] = 'server'
                if change == 'reserved':
                    commands.nodes['node-1']['reservation'] = 'conductor'
                if change == 'running':
                    commands.states['domain-1'] = 'running'
                before = copy.deepcopy(commands.xml)
                with self.assertRaises(RuntimeError):
                    mod.resize(commands, 512)
                self.assertEqual(before, commands.xml)
                self.assertFalse(any(call[:3] == ('baremetal', 'node', 'maintenance') for call in commands.calls))

    def test_property_failure_restores_xml_memory_and_maintenance(self):
        commands = FakeCommands()
        before = copy.deepcopy(commands.xml)
        original = commands.osc
        failed = False
        def osc(*args, **kwargs):
            nonlocal failed
            if args[:4] == ('baremetal', 'node', 'set', 'node-1') and not failed:
                failed = True
                raise RuntimeError('injected OSC failure on second node')
            return original(*args, **kwargs)
        commands.osc = osc
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            mod.resize(commands, 2048)
        self.assertEqual(before, commands.xml)
        self.assertEqual(commands.nodes['node-0']['properties']['memory_mb'], '4096')
        self.assertFalse(any(node['maintenance'] for node in commands.nodes.values()))

    def test_duplicate_domain_is_rejected_and_invalid_sizes_are_rejected(self):
        commands = FakeCommands()
        commands.nodes['node-1']['driver_info']['redfish_system_id'] = 'domain-0'
        with self.assertRaisesRegex(RuntimeError, 'same domain'):
            mod.resize(commands, 3072)
        with self.assertRaises(ValueError):
            mod.resize(FakeCommands(), 1000)

    def test_association_race_after_maintenance_prevents_resize(self):
        commands = FakeCommands()
        original = commands.osc
        def osc(*args, **kwargs):
            if args[:3] == ('baremetal', 'node', 'maintenance') and args[3] == 'set':
                commands.nodes['node-1']['instance_uuid'] = 'racing-server'
            return original(*args, **kwargs)
        commands.osc = osc
        before = copy.deepcopy(commands.xml)
        with self.assertRaisesRegex(RuntimeError, 'associated'):
            mod.resize(commands, 1024)
        self.assertEqual(commands.xml, before)
        self.assertFalse(any(node['maintenance'] for node in commands.nodes.values()))


if __name__ == '__main__':
    unittest.main()
