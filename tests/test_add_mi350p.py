"""Expansion ownership, crash recovery and persistent VM identity checks."""
from contextlib import ExitStack, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

SPEC = importlib.util.spec_from_file_location('add_mi350p', Path(__file__).parents[1] / 'guest/add-mi350p.py')
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)

SOURCE_XML = '''<domain type="kvm"><name>node-0</name><uuid>old</uuid>
<memory unit="KiB">4194304</memory><currentMemory unit="KiB">4194304</currentMemory>
<vcpu>2</vcpu><os><type arch="aarch64">hvm</type><nvram template="vars">old-vars</nvram><boot dev="hd"/></os>
<devices><disk><source file="old-disk"/><boot order="1"/><alias name="old-disk"/></disk>
<interface type="ethernet"><mac address="52:54:00:00:00:01"/><target dev="ovs-node-0i1"/><boot order="2"/></interface>
<serial type="file"><source path="old-console"/></serial><console type="file"><source path="old-console"/></console>
</devices><seclabel type="dynamic"/></domain>'''
INFO = {'format': 'qcow2', 'virtual-size': 5 * 2**30}


def sources():
    return [dict(uuid=str(index), name=f'lima-vm-{index}', provision_state='available',
                 driver='redfish', driver_info={'redfish_system_id': f'/redfish/v1/Systems/node-{index-1}'},
                 traits=[trait])
            for index, trait in enumerate(('CUSTOM_GPU_A100', 'CUSTOM_GPU_H100'), 1)]


class ExpansionTests(unittest.TestCase):
    def record(self):
        return {'domain_uuid': 'new-domain', 'mac': '52:54:00:12:34:56'}

    def test_clone_separates_all_persistent_resources_and_resets_network_boot(self):
        record = self.record()
        xml = mod.clone_xml(SOURCE_XML, record['domain_uuid'], record['mac'])
        mod.verify_xml(xml, record)
        tree = ET.fromstring(xml)
        self.assertEqual(tree.findtext('name'), 'node-2')
        self.assertEqual(tree.findtext('os/nvram'), mod.NVRAM)
        self.assertEqual(tree.find('os/nvram').get('template'), 'vars')
        self.assertEqual([item.get('dev') for item in tree.findall('os/boot')], ['network'])
        self.assertFalse(tree.findall('devices/*/boot'))
        self.assertFalse(tree.findall('.//alias'))
        self.assertFalse(tree.findall('.//seclabel'))
        self.assertEqual(tree.find('devices/disk/source').get('file'), mod.DISK)
        self.assertEqual(tree.find('devices/interface/target').get('dev'), mod.INTERFACE)
        self.assertEqual(tree.find('devices/serial/source').get('path'), mod.CONSOLE)
        self.assertEqual(tree.find('devices/console/source').get('path'), mod.CONSOLE)
        self.assertEqual(ET.fromstring(SOURCE_XML).findtext('name'), 'node-0')

    def test_verify_rejects_wrong_identity_disk_nic_cpu_and_ram(self):
        record = self.record()
        original = mod.clone_xml(SOURCE_XML, record['domain_uuid'], record['mac'])
        for path, attribute, value in [('uuid', None, 'foreign'), ('vcpu', None, '2'),
                                       ('memory', None, '1048576'), ('currentMemory', None, '1048576'),
                                       ('devices/disk/source', 'file', 'foreign-disk'),
                                       ('devices/interface/mac', 'address', 'foreign-mac')]:
            with self.subTest(path=path):
                tree = ET.fromstring(original)
                if attribute:
                    tree.find(path).set(attribute, value)
                else:
                    tree.find(path).text = value
                with self.assertRaises(RuntimeError):
                    mod.verify_xml(ET.tostring(tree, encoding='unicode'), record)

    def test_verify_accepts_libvirt_normalized_memory_units(self):
        record = self.record()
        tree = ET.fromstring(mod.clone_xml(SOURCE_XML, record['domain_uuid'], record['mac']))
        for path in ('memory', 'currentMemory'):
            tree.find(path).text = '3072'
            tree.find(path).set('unit', 'MiB')
        mod.verify_xml(ET.tostring(tree, encoding='unicode'), record)

    def test_busy_or_associated_source_is_rejected(self):
        base = dict(name='lima-vm-1', provision_state='available')
        for values in [dict(provision_state='active'), dict(instance_uuid='server'),
                       dict(reservation='conductor'), dict(target_provision_state='available')]:
            with self.subTest(values=values), self.assertRaises(RuntimeError):
                mod.idle(dict(base, **values))

    def test_masked_secret_rejected_but_literal_asterisk_password_allowed(self):
        self.assertFalse(mod.unmasked_password('******'))
        self.assertFalse(mod.unmasked_password(None))
        self.assertFalse(mod.unmasked_password(''))
        self.assertTrue(mod.unmasked_password('valid*secret'))

    def test_explicit_password_overrides_only_masked_password_and_system_id(self):
        source = {'driver_info': {'redfish_username': 'admin', 'redfish_password': '******',
                                  'redfish_address': 'http://emulator:9132',
                                  'redfish_system_id': '/redfish/v1/Systems/node-0'}}
        info = mod.redfish_info(source, 'verified*password')
        self.assertEqual(info['redfish_password'], 'verified*password')
        self.assertEqual(info['redfish_system_id'], '/redfish/v1/Systems/node-2')
        self.assertEqual(info['redfish_address'], source['driver_info']['redfish_address'])
        self.assertEqual(source['driver_info']['redfish_password'], '******')
        with self.assertRaisesRegex(RuntimeError, 'Unmasked BMC'):
            mod.redfish_info(source)
        with self.assertRaisesRegex(RuntimeError, 'Unmasked BMC'):
            mod.redfish_info(source, '******')

    def test_disk_crash_after_image_creation_is_validated_without_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            disk = Path(directory) / 'disk'
            disk.write_bytes(b'existing qcow data')
            record = {'disk_inode': disk.stat().st_ino}
            with patch.object(mod, 'DISK', str(disk)), patch.object(mod, 'run', return_value=json.dumps(INFO)) as run, \
                    patch.object(mod, 'save') as save:
                mod.ensure_disk(record)
            self.assertTrue(record['disk_created'])
            self.assertEqual(disk.read_bytes(), b'existing qcow data')
            self.assertEqual(run.call_args.args[:2], ('qemu-img', 'info'))
            self.assertEqual(run.call_count, 1)
            save.assert_called_once_with(record)

    def test_owned_empty_file_initialized_once_and_second_run_only_inspects(self):
        with tempfile.TemporaryDirectory() as directory:
            disk = Path(directory) / 'disk'
            record = {}
            def run(*args):
                if args[1] == 'create':
                    disk.write_bytes(b'new qcow data')
                    return ''
                return json.dumps(INFO)
            with patch.object(mod, 'DISK', str(disk)), patch.object(mod, 'run', side_effect=run) as mocked, \
                    patch.object(mod, 'save'):
                mod.ensure_disk(record)
                mod.ensure_disk(record)
            self.assertEqual(sum(call.args[1] == 'create' for call in mocked.call_args_list), 1)
            self.assertEqual(disk.read_bytes(), b'new qcow data')

    def test_foreign_or_replaced_disk_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            disk = Path(directory) / 'disk'
            disk.write_bytes(b'foreign')
            with patch.object(mod, 'DISK', str(disk)), patch.object(mod, 'run') as run:
                with self.assertRaises(FileExistsError):
                    mod.ensure_disk({})
                with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                    mod.ensure_disk({'disk_inode': disk.stat().st_ino + 1})
                run.assert_not_called()
            self.assertEqual(disk.read_bytes(), b'foreign')

    def test_crash_recovery_rejects_backing_chain_without_marking_created(self):
        with tempfile.TemporaryDirectory() as directory:
            disk = Path(directory) / 'disk'
            disk.write_bytes(b'foreign backing chain')
            record = {'disk_inode': disk.stat().st_ino}
            with patch.object(mod, 'DISK', str(disk)), \
                    patch.object(mod, 'run', return_value=json.dumps(dict(INFO, **{'backing-filename': 'parent'}))), \
                    patch.object(mod, 'save') as save:
                with self.assertRaisesRegex(RuntimeError, 'backing chain'):
                    mod.ensure_disk(record)
                save.assert_not_called()
            self.assertNotIn('disk_created', record)

    def environment(self, stack, directory, memory=15):
        state = Path(directory)
        (state / 'backend').write_text('vm')
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == '/proc/meminfo':
                return f'MemTotal: {int(memory * 1024 * 1024)} kB\n'
            return original(path, *args, **kwargs)
        stack.enter_context(patch.object(mod, 'STATE', state))
        stack.enter_context(patch.object(mod, 'JOURNAL', state / 'journal.json'))
        stack.enter_context(patch.object(mod.os, 'geteuid', return_value=0))
        stack.enter_context(patch.object(Path, 'read_text', read))
        for name in ('DISK', 'NVRAM', 'CONSOLE'):
            stack.enter_context(patch.object(mod, name, str(state / name)))
        return state

    def test_insufficient_outer_ram_refuses_before_cloud_or_disk_mutation(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            self.environment(stack, directory, memory=12)
            cloud = stack.enter_context(patch.object(mod, 'osc'))
            with self.assertRaisesRegex(RuntimeError, '15 GiB'):
                mod.main([])
            cloud.assert_not_called()
            self.assertFalse(Path(mod.DISK).exists())

    def test_unjournaled_domain_conflict_refuses_without_mutating(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            self.environment(stack, directory)
            nodes = sources()
            def osc(*args):
                self.assertNotIn('--detail', args)
                self.assertNotIn('--unmask', args)
                return nodes if args[2] == 'list' else nodes[int(args[3][-1]) - 1]
            stack.enter_context(patch.object(mod, 'osc', side_effect=osc))
            stack.enter_context(patch.object(mod, 'virsh', side_effect=lambda *a: 'node-2' if a[0] == 'list' else 'shut off'))
            run = stack.enter_context(patch.object(mod, 'run'))
            with self.assertRaisesRegex(RuntimeError, 'without an ownership journal'):
                mod.main([])
            run.assert_not_called()
            self.assertFalse(mod.JOURNAL.exists())
            self.assertFalse(Path(mod.DISK).exists())

    def test_completed_expansion_rerun_preserves_domain_disk_and_node(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            state = self.environment(stack, directory)
            nodes = sources()
            record = dict(self.record(), schema=1, sources=['1', '2'], node_uuid='3', complete=True,
                          disk_created=True)
            Path(mod.DISK).write_bytes(b'deployed guest disk')
            record['disk_inode'] = Path(mod.DISK).stat().st_ino
            mod.JOURNAL.write_text(json.dumps(record))
            xml = mod.clone_xml(SOURCE_XML, record['domain_uuid'], record['mac'])
            third = dict(uuid='3', name=mod.NAME, driver='redfish', provision_state='available',
                         driver_info={'redfish_system_id': '/redfish/v1/Systems/node-2'})
            def osc(*args):
                self.assertNotIn('--detail', args)
                self.assertNotIn('--unmask', args)
                if args[:3] == ('baremetal', 'port', 'list'):
                    return [{'address': record['mac']}]
                if args[2] == 'list':
                    return [*nodes, third]
                if args[3] == '3':
                    return third
                return nodes[int(args[3][-1]) - 1]
            def virsh(*args):
                return {'list': 'node-0\nnode-1\nnode-2', 'domstate': 'shut off', 'dumpxml': xml}[args[0]]
            cloud = stack.enter_context(patch.object(mod, 'osc', side_effect=osc))
            hypervisor = stack.enter_context(patch.object(mod, 'virsh', side_effect=virsh))
            commands = stack.enter_context(patch.object(mod, 'run', side_effect=lambda *a: json.dumps(INFO) if a[0] == 'qemu-img' else ''))
            with redirect_stdout(io.StringIO()):
                mod.main([])
            self.assertEqual(Path(mod.DISK).read_bytes(), b'deployed guest disk')
            self.assertFalse(any('create' in call.args for call in cloud.call_args_list))
            self.assertFalse(any('define' in call.args for call in hypervisor.call_args_list))
            self.assertFalse(any('create' in call.args for call in commands.call_args_list))
            self.assertEqual(json.loads(mod.JOURNAL.read_text())['node_uuid'], '3')


if __name__ == '__main__':
    unittest.main()
