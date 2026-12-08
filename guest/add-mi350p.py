#!/usr/bin/env python3
"""Add the third, MI350P-labelled backing VM to the retained two-node lab.

Run as root in ironic-vm after resizing the outer VM to at least 15 GiB.
This helper only enrolls hardware; the host must persist node_count=3 and seed.
An interrupted operation reuses its private journal and never removes resources.
A crash between exclusive disk creation and recording its inode deliberately
requires manual inspection; an unclaimed existing file is never adopted.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET

STATE = Path('/opt/stack/lab-state')
JOURNAL = STATE / 'mi350p-expansion.json'
REASON = 'ironic-lab MI350P expansion'
DOMAIN = 'node-2'
NAME = 'lima-vm-3'
DISK = '/var/lib/libvirt/images/node-2.qcow2'
NVRAM = '/var/lib/libvirt/images/AAVMF_VARS.fd-node-2'
CONSOLE = '/opt/stack/logs/ironic-bm-logs/node-2_console.log'
INTERFACE = 'ovs-node-2i1'


def run(*args):
    result = subprocess.run(list(map(str, args)), text=True, capture_output=True, timeout=120)
    if result.returncode:
        # Do not echo argv: OpenStack commands may contain BMC credentials.
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode}): {result.stderr.strip()}')
    return result.stdout.strip()


def osc(*args, output=True):
    command = ['sudo', '-u', 'stack', '-H', 'bash', '-c',
               'cd /opt/stack; source /opt/ironic-lab/cloud.sh; exec openstack "$@"',
               'bash', '--os-cloud', 'devstack-system-admin',
               '--os-baremetal-api-version', '1.82', *args]
    if output:
        command += ['-f', 'json']
    result = run(*command)
    return json.loads(result) if output else result


def virsh(*args):
    return run('virsh', '-c', 'qemu:///system', *args)


def save(record):
    descriptor, temporary = tempfile.mkstemp(prefix='.mi350p-', dir=STATE)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(record, handle, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, JOURNAL)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def idle(node):
    if (node['provision_state'] not in ('enroll', 'manageable', 'available')
            or node.get('instance_uuid') or node.get('reservation')
            or node.get('target_provision_state')):
        raise RuntimeError(f"Refusing busy node {node['name']}")


def clone_xml(xml, identifier, mac):
    tree = ET.fromstring(xml)
    tree.find('name').text = DOMAIN
    tree.find('uuid').text = identifier
    for element in ('memory', 'currentMemory'):
        tree.find(element).text = '3145728'
        tree.find(element).set('unit', 'KiB')
    tree.find('vcpu').text = '1'
    os_tree = tree.find('os')
    os_tree.find('nvram').text = NVRAM
    for item in list(os_tree.findall('boot')):
        os_tree.remove(item)
    ET.SubElement(os_tree, 'boot', {'dev': 'network'})
    disks = tree.findall('devices/disk')
    interfaces = tree.findall('devices/interface')
    if len(disks) != 1 or len(interfaces) != 1:
        raise RuntimeError('Expected a single disk and NIC in source domain')
    disks[0].find('source').set('file', DISK)
    interfaces[0].find('mac').set('address', mac)
    interfaces[0].find('target').set('dev', INTERFACE)
    for item in tree.findall('devices/*/boot'):
        for parent in tree.findall('devices/*'):
            if item in list(parent):
                parent.remove(item)
                break
    for element in tree.findall('devices/serial/source') + tree.findall('devices/console/source'):
        if 'path' in element.attrib:
            element.set('path', CONSOLE)
    # Persistent XML should contain no runtime-generated identity or device aliases.
    for parent in tree.iter():
        for item in list(parent):
            if item.tag in ('alias', 'seclabel'):
                parent.remove(item)
    return ET.tostring(tree, encoding='unicode')


def verify_xml(xml, record):
    tree = ET.fromstring(xml)
    expected = {'name': DOMAIN, 'uuid': record['domain_uuid'], 'os/nvram': NVRAM}
    for key, value in expected.items():
        if tree.findtext(key) != value:
            raise RuntimeError(f'Conflicting domain field {key}')
    if tree.findtext('vcpu', '').strip() != '1':
        raise RuntimeError('Conflicting domain CPU count')
    for name in ('memory', 'currentMemory'):
        element = tree.find(name)
        units = {'KiB': 1, 'MiB': 1024, 'GiB': 1024 * 1024}
        multiplier = units.get(element.get('unit', 'KiB')) if element is not None else None
        if multiplier is None or int(element.text) * multiplier != 3145728:
            raise RuntimeError('Conflicting domain RAM')
    if len(tree.findall('devices/disk')) != 1 or len(tree.findall('devices/interface')) != 1:
        raise RuntimeError('Conflicting domain disk or NIC count')
    if (tree.find('devices/disk/source').get('file') != DISK
            or tree.find('devices/interface/mac').get('address') != record['mac']
            or tree.find('devices/interface/target').get('dev') != INTERFACE):
        raise RuntimeError('Conflicting domain disk or NIC')


def ensure_disk(record):
    # A newly created file is claimed by inode before qemu-img initializes it.
    if 'disk_inode' not in record:
        descriptor = os.open(DISK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        record['disk_inode'] = Path(DISK).stat().st_ino
        save(record)
    if not Path(DISK).exists() or Path(DISK).stat().st_ino != record['disk_inode']:
        raise RuntimeError('Owned disk identity changed; refusing to modify it')
    # A crash after image creation but before saving must never truncate it.
    if Path(DISK).stat().st_size == 0 and not record.get('disk_created'):
        run('qemu-img', 'create', '-f', 'qcow2', DISK, '5G')
    info = json.loads(run('qemu-img', 'info', '--output=json', DISK))
    if info.get('format') != 'qcow2' or info.get('virtual-size') != 5 * 2**30 or info.get('backing-filename'):
        raise RuntimeError('Unexpected backing disk format, size or backing chain')
    if not record.get('disk_created'):
        record['disk_created'] = True
        save(record)


def unmasked_password(value):
    return isinstance(value, str) and bool(value) and set(value) != {'*'}


def redfish_info(source, password=None):
    info = dict(source['driver_info'], redfish_system_id='/redfish/v1/Systems/' + DOMAIN)
    if password is not None:
        info['redfish_password'] = password
    if not unmasked_password(info.get('redfish_password')):
        raise RuntimeError('Unmasked BMC credentials are required; provide LAB_REDFISH_PASSWORD or --redfish-password')
    return info


def expand(args):
    if os.geteuid() != 0:
        raise RuntimeError('Run as root inside ironic-vm')
    os.environ['LC_ALL'] = 'C'
    if (STATE / 'backend').read_text().strip() != 'vm':
        raise RuntimeError('This is not the VM backend')
    memory_kib = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                          if line.startswith('MemTotal:')))
    if memory_kib < 14.5 * 1024 * 1024:
        raise RuntimeError('Resize the outer Lima VM to at least 15 GiB first')
    sources = [osc('baremetal', 'node', 'show', name)
               for name in ('lima-vm-1', 'lima-vm-2')]
    for source in sources:
        idle(source)
        if source.get('driver') != 'redfish':
            raise RuntimeError('Expected Redfish source nodes')
        system = source['driver_info']['redfish_system_id'].rstrip('/').split('/')[-1]
        if virsh('domstate', system) != 'shut off':
            raise RuntimeError('Existing backing VMs must be powered off')
    if [source['uuid'] for source in sources] != sorted(source['uuid'] for source in sources):
        raise RuntimeError('Existing UUID order does not match the retained A100/H100 profile order')
    for source, trait in zip(sources, ('CUSTOM_GPU_A100', 'CUSTOM_GPU_H100')):
        if trait not in source.get('traits', []):
            raise RuntimeError('Existing GPU profiles do not match the retained A100/H100 nodes')
    existing = osc('baremetal', 'node', 'list')
    identifiers = {item['uuid'] for item in existing}
    domains = virsh('list', '--all', '--name').splitlines()
    if JOURNAL.exists():
        record = json.loads(JOURNAL.read_text())
        if record.get('schema') != 1 or record.get('sources') != [s['uuid'] for s in sources]:
            raise RuntimeError('Expansion journal does not match these source nodes')
        if any(item['uuid'] not in {*record['sources'], record['node_uuid']} for item in existing):
            raise RuntimeError('Unexpected Ironic nodes; expansion refused')
    else:
        if identifiers != {source['uuid'] for source in sources}:
            raise RuntimeError('Expected exactly the two existing lab nodes')
        if DOMAIN in domains or any(Path(path).exists() for path in (DISK, NVRAM, CONSOLE)):
            raise RuntimeError('New domain or paths already exist without an ownership journal')
        if INTERFACE in run('ovs-vsctl', 'list-ports', 'brbm').splitlines():
            raise RuntimeError('Target OVS port already exists without an ownership journal')
        node_uuid = str(uuid.uuid4())
        while node_uuid <= max(identifiers):
            node_uuid = str(uuid.uuid4())
        record = {'schema': 1, 'sources': [s['uuid'] for s in sources],
                  'node_uuid': node_uuid, 'domain_uuid': str(uuid.uuid4()),
                  'mac': '52:54:00:' + ':'.join(f'{byte:02x}' for byte in os.urandom(3)),
                  'disk': DISK, 'nvram': NVRAM, 'domain': DOMAIN, 'name': NAME}
        record['xml'] = clone_xml(virsh('dumpxml', 'node-0', '--inactive'), record['domain_uuid'], record['mac'])
        save(record)
    ensure_disk(record)
    if DOMAIN not in domains:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.xml') as handle:
            handle.write(record['xml'])
            handle.flush()
            virsh('define', handle.name)
    verify_xml(virsh('dumpxml', DOMAIN, '--inactive'), record)
    if virsh('domstate', DOMAIN) != 'shut off':
        raise RuntimeError('New domain must be powered off')
    run('ovs-vsctl', '--may-exist', 'add-port', 'brbm', INTERFACE)
    if record['node_uuid'] not in identifiers:
        source = sources[0]
        command = ['baremetal', 'node', 'create', '--uuid', record['node_uuid'],
                   '--name', NAME, '--driver', 'redfish', '--resource-class', 'baremetal']
        for kind in ('boot', 'deploy', 'network', 'management', 'power', 'inspect', 'raid', 'rescue', 'storage', 'bios'):
            if source.get(kind + '_interface'):
                command += ['--' + kind + '-interface', source[kind + '_interface']]
        info = redfish_info(source, args.redfish_password)
        for key, value in info.items():
            command += ['--driver-info', f'{key}={value}']
        for key, value in dict(source['properties'], memory_mb=3072).items():
            command += ['--property', f'{key}={json.dumps(value) if isinstance(value, (dict, list)) else value}']
        if source.get('shard'):
            command += ['--shard', source['shard']]
        osc(*command)
    node = osc('baremetal', 'node', 'show', record['node_uuid'])
    if (node.get('name') != NAME or node.get('driver') != 'redfish'
            or node.get('driver_info', {}).get('redfish_system_id') != '/redfish/v1/Systems/' + DOMAIN):
        raise RuntimeError('Conflicting Ironic node identity')
    idle(node)
    ports = osc('baremetal', 'port', 'list', '--node', record['node_uuid'], '--long')
    if ports and (len(ports) != 1 or ports[0]['address'] != record['mac']):
        raise RuntimeError('Conflicting new-node ports')
    if not ports:
        source_ports = osc('baremetal', 'port', 'list', '--node', sources[0]['uuid'], '--long')
        if len(source_ports) != 1:
            raise RuntimeError('Expected one source Ironic port')
        source_port = source_ports[0]
        command = ['baremetal', 'port', 'create', '--node', record['node_uuid'], record['mac']]
        connection = dict(source_port.get('local_link_connection') or {})
        if connection:
            connection['port_id'] = INTERFACE
        for key, value in connection.items():
            command += ['--local-link-connection', f'{key}={value}']
        if source_port.get('physical_network'):
            command += ['--physical-network', source_port['physical_network']]
        osc(*command)
    # Enrollment remains unschedulable until the host's normal seed manages/provides it.
    # Preserve foreign maintenance holds rather than clearing them during recovery.
    if node.get('maintenance') and node.get('maintenance_reason') != REASON:
        raise RuntimeError('New node has a foreign maintenance hold')
    if node['provision_state'] != 'enroll':
        if not record.get('complete'):
            raise RuntimeError('Unexpected state: incomplete expansion node was moved out of enroll')
    record['complete'] = True
    save(record)
    print(json.dumps({'name': NAME, 'node_uuid': record['node_uuid'], 'domain': DOMAIN,
                      'memory_mib': 3072, 'disk_gib': 5, 'next': 'persist node_count=3 and run lab seed'}, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--redfish-password', default=os.environ.get('LAB_REDFISH_PASSWORD'),
                        help='verified emulator password; prefer LAB_REDFISH_PASSWORD to avoid exposing it in process arguments')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise RuntimeError('Run as root inside ironic-vm')
    with (STATE / 'mi350p-expansion.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return expand(args)


if __name__ == '__main__':
    main()
