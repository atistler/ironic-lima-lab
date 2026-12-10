#!/usr/bin/env python3
"""Resize configured idle VM-backed lab nodes; run as root inside ironic-vm.

This changes persistent libvirt XML and Ironic properties only. It neither boots
nodes nor establishes that a memory size can deploy IPA or run the guest OS.
"""
import argparse
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlparse, unquote
import xml.etree.ElementTree as ET

SIZES = (512, 1024, 2048, 3072, 4096)
NAMES = ('lima-vm-1', 'lima-vm-2')


def run(args):
    result = subprocess.run(list(map(str, args)), text=True, capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed: {result.stderr.strip()}')
    return result.stdout


class Commands:
    def osc(self, *args, output=True):
        command = ['sudo', '-u', 'stack', '-H', 'bash', '-c',
                   'cd /opt/stack; source /opt/ironic-lab/cloud.sh; exec openstack "$@"', 'bash',
                   '--os-cloud', 'devstack-system-admin', '--os-baremetal-api-version', '1.82', *args]
        if output:
            command += ['-f', 'json']
        result = run(command)
        return json.loads(result) if output else result

    def virsh(self, *args):
        return run(['virsh', '-c', 'qemu:///system', *args]).strip()

    def define(self, xml):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.xml') as handle:
            handle.write(xml)
            handle.flush()
            self.virsh('define', handle.name)


def idle(node):
    if (node.get('provision_state') not in ('available', 'manageable', 'enroll')
            or node.get('instance_uuid') or node.get('reservation')
            or node.get('target_provision_state')):
        raise RuntimeError(f"refusing busy/associated node {node.get('name')}: {node.get('provision_state')}")


def system_id(node):
    info = node.get('driver_info', {})
    value = info.get('redfish_system_id')
    if node.get('driver') != 'redfish' or not value:
        raise RuntimeError(f"{node.get('name')} is not a Redfish-backed lab node")
    identifier = unquote(urlparse(value).path.rstrip('/').split('/')[-1])
    if not identifier or identifier in ('.', '..'):
        raise RuntimeError('invalid Redfish system ID')
    return identifier


def resize_xml(xml, memory):
    tree = ET.fromstring(xml)
    if tree.tag != 'domain':
        raise RuntimeError('expected libvirt domain XML')
    for name in ('memory', 'currentMemory'):
        element = tree.find(name)
        if element is None:
            element = ET.SubElement(tree, name)
        element.set('unit', 'MiB')
        element.text = str(memory)
    return ET.tostring(tree, encoding='unicode')


def powered_off(commands, identifier):
    # Force C locale in main so virsh's state is stable across guest locales.
    if commands.virsh('domstate', identifier).strip() != 'shut off':
        raise RuntimeError(f'refusing running/non-shutoff domain {identifier}')


def resize(commands, memory, names=NAMES):
    if memory not in SIZES:
        raise ValueError(f'memory must be one of {SIZES}')
    records = []
    # Resolve only explicitly named lab nodes, never enumerate/mutate all domains.
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError('at least two distinct lab node names are required')
    for name in names:
        node = commands.osc('baremetal', 'node', 'show', name)
        if node.get('name') != name:
            raise RuntimeError(f'expected lab node {name}')
        idle(node)
        domain = commands.virsh('domuuid', system_id(node))
        xml = commands.virsh('dumpxml', domain, '--inactive')
        tree = ET.fromstring(xml)
        if tree.findtext('uuid') != domain:
            raise RuntimeError('libvirt UUID mismatch')
        powered_off(commands, domain)
        properties = node.get('properties', {})
        records.append({'node': node, 'domain': domain, 'xml': xml,
                        'has_memory': 'memory_mb' in properties,
                        'memory': properties.get('memory_mb')})
    if len({record['domain'] for record in records}) != len(names):
        raise RuntimeError('lab nodes unexpectedly refer to the same domain')

    held, changed = [], []
    try:
        for record in records:
            node = record['node']
            if not node.get('maintenance'):
                commands.osc('baremetal', 'node', 'maintenance', 'set', node['uuid'],
                             '--reason', 'lab memory sizing', output=False)
                held.append(node['uuid'])
        # Maintenance blocks new scheduling; recheck associations after acquiring it.
        for record in records:
            node = commands.osc('baremetal', 'node', 'show', record['node']['uuid'])
            idle(node)
            if not node.get('maintenance'):
                raise RuntimeError('node did not enter maintenance')
            if system_id(node) != system_id(record['node']):
                raise RuntimeError('Redfish system changed during preflight')
            powered_off(commands, record['domain'])
        for record in records:
            changed.append(record)
            commands.define(resize_xml(record['xml'], memory))
            commands.osc('baremetal', 'node', 'set', record['node']['uuid'],
                         '--property', f'memory_mb={memory}', output=False)
        for record in records:
            node = commands.osc('baremetal', 'node', 'show', record['node']['uuid'])
            if str(node['properties'].get('memory_mb')) != str(memory):
                raise RuntimeError('Ironic memory update did not persist')
            actual = ET.fromstring(commands.virsh('dumpxml', record['domain'], '--inactive'))
            for element in ('memory', 'currentMemory'):
                field = actual.find(element)
                # libvirt normalizes MiB to KiB in dumpxml.
                multiplier = {'KiB': 1, 'MiB': 1024, 'GiB': 1024 * 1024}.get(field.get('unit', 'KiB')) if field is not None else None
                if multiplier is None or int(field.text) * multiplier != memory * 1024:
                    raise RuntimeError('persistent libvirt memory verification failed')
    except Exception as error:
        failures = []
        for record in reversed(changed):
            try:
                powered_off(commands, record['domain'])
                commands.define(record['xml'])
                if record['has_memory']:
                    commands.osc('baremetal', 'node', 'set', record['node']['uuid'],
                                 '--property', 'memory_mb=' + str(record['memory']), output=False)
                else:
                    commands.osc('baremetal', 'node', 'unset', record['node']['uuid'],
                                 '--property', 'memory_mb', output=False)
            except Exception as rollback_error:
                failures.append(str(rollback_error))
        if failures:
            # Keep our maintenance locks if rollback is incomplete.
            held.clear()
            raise RuntimeError(f'{error}; rollback incomplete, nodes remain in maintenance: {failures}') from error
        raise
    finally:
        failures = []
        for identifier in held:
            try:
                commands.osc('baremetal', 'node', 'maintenance', 'unset', identifier, output=False)
            except Exception as error:
                failures.append(f'{identifier}: {error}')
        if failures:
            raise RuntimeError('could not restore maintenance state: ' + '; '.join(failures))
    return [{'name': record['node']['name'], 'node': record['node']['uuid'],
             'domain': record['domain'], 'memory_mb': memory} for record in records]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', required=True, choices=['vm'])
    parser.add_argument('memory_mib', type=int, choices=SIZES)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('run as root inside the VM backend Lima guest')
    os.environ['LC_ALL'] = 'C'
    # The persisted DevStack configuration distinguishes the fake backend.
    config = Path('/opt/stack/devstack/local.conf').read_text()
    count = re.search(r'^IRONIC_VM_COUNT=([0-9]+)$', config, re.M)
    if count is None or int(count[1]) < 2 or 'IRONIC_DEPLOY_DRIVER=redfish' not in config.splitlines():
        parser.error('guest configuration is not the VM backend with at least two nodes')
    names = tuple(f'lima-vm-{index}' for index in range(1, int(count[1]) + 1))
    print(json.dumps(resize(Commands(), args.memory_mib, names), indent=2))
    print('Persistent memory changed. Run real deploy/login/delete/redeploy checks before recording a viable size.')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
