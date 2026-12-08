#!/usr/bin/env python3
"""Additional live checks: Horizon, Neutron agents, and real VM deployment/login."""
import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import http.cookiejar
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid


class Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None
        self.select = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.current = {'action': attrs.get('action', ''), 'fields': {}, 'password': False}
            self.forms.append(self.current)
        elif self.current is not None:
            if tag == 'input' and 'name' in attrs and 'disabled' not in attrs:
                if attrs.get('type', '').lower() == 'password':
                    self.current['password'] = True
                if attrs.get('type', '').lower() not in ('submit', 'button', 'checkbox', 'radio') or 'checked' in attrs:
                    self.current['fields'][attrs['name']] = attrs.get('value', '')
            elif tag == 'select' and 'name' in attrs:
                self.select = attrs['name']
            elif tag == 'option' and self.select:
                fields = self.current['fields']
                if self.select not in fields or 'selected' in attrs:
                    fields[self.select] = attrs.get('value', '')

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None
        elif tag == 'form':
            self.current = None


def login_form(html, page_url):
    parser = Forms()
    parser.feed(html)
    forms = [form for form in parser.forms if form['password']]
    if len(forms) != 1 or not forms[0]['fields'].get('csrfmiddlewaretoken'):
        raise ValueError('Horizon must expose one password form with a CSRF token')
    action = urllib.parse.urljoin(page_url, forms[0]['action'])
    if urllib.parse.urlsplit(action)[:2] != urllib.parse.urlsplit(page_url)[:2]:
        raise ValueError('Horizon login form action points to a different origin')
    return action, forms[0]['fields']


def is_alive(value):
    return value is True or str(value).strip().lower() in ('true', ':-)', 'up')


def deployment_evidence(journal):
    lines = journal.lower().splitlines()
    return {
        'ipa_callback': any(re.search(r'heartbeat (?:from|for|received)|(?:received|processing).*heartbeat|agent.*callback', line) for line in lines),
        'image_write': any(re.search(r'(?:deploy\.deploy|deploy\.write_image|write_image).*(?:complete|success)|(?:complete|success).*(?:deploy\.deploy|deploy\.write_image|write_image)|image.*(?:written|write complete)', line) for line in lines),
    }


def server_addresses(addresses, network):
    if isinstance(addresses, dict):
        values = addresses.get(network, [])
        if isinstance(values, str):
            values = values.split(',')
    else:
        groups = {key.strip(): value for key, value in
                  (item.split('=', 1) for item in str(addresses).split(';') if '=' in item)}
        values = groups.get(network, '').split(',')
    result = []
    for value in values:
        if isinstance(value, dict):
            value = value.get('addr', '')
        try:
            address = ipaddress.ip_address(value.strip())
            if address.version == 4:
                result.append(str(address))
        except (ValueError, AttributeError):
            continue
    return result


def execute(args, timeout=60, check=True):
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=check)


def cloud_module():
    spec = importlib.util.spec_from_file_location('lab_cloud', Path(__file__).with_name('lab-openstack.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def admin_password():
    if os.getenv('LAB_ADMIN_PASSWORD'):
        return os.environ['LAB_ADMIN_PASSWORD']
    path = Path(os.getenv('LAB_LOCAL_CONF', '/opt/stack/devstack/local.conf'))
    for line in path.read_text().splitlines():
        if line.startswith('ADMIN_PASSWORD='):
            values = shlex.split(line.partition('=')[2])
            if len(values) == 1 and values[0]:
                return values[0]
    raise RuntimeError('Cannot read ADMIN_PASSWORD from local.conf; set LAB_LOCAL_CONF or LAB_ADMIN_PASSWORD')


def horizon(directory):
    url = os.getenv('LAB_HORIZON_URL', 'http://127.0.0.1/dashboard/')
    jar = http.cookiejar.CookieJar()
    browser = urllib.request.build_opener(cloud_module().SameOriginRedirects(),
                                          urllib.request.HTTPCookieProcessor(jar))
    with browser.open(url, timeout=30) as response:
        page_url = response.url
        html = response.read().decode('utf-8')
    action, fields = login_form(html, page_url)
    fields.update(username='admin', password=admin_password())
    if 'domain' in fields:
        fields['domain'] = 'Default'
    request = urllib.request.Request(action, data=urllib.parse.urlencode(fields).encode(),
                                     headers={'Referer': page_url})
    with browser.open(request, timeout=60) as response:
        final_url = response.url
        page = response.read().decode('utf-8')
    parsed = Forms()
    parsed.feed(page)
    if (any(form['password'] for form in parsed.forms) or '/auth/login' in final_url
            or 'logout' not in page.lower() or not any(cookie.name == 'sessionid' for cookie in jar)):
        raise AssertionError('Horizon did not establish an authenticated dashboard session')
    result = {'authenticated': True, 'dashboard_path': urllib.parse.urlsplit(final_url).path}
    (directory / 'horizon.json').write_text(json.dumps(result, indent=2) + '\n')
    print('Horizon admin login passed (credentials and cookies omitted).', flush=True)


def wait_neutron_agents(cloud, directory):
    wanted = {'Open vSwitch agent', 'L3 agent', 'DHCP agent', 'Metadata agent'}
    timeout = int(os.getenv('LAB_NEUTRON_AGENT_TIMEOUT', '180'))
    if timeout <= 0:
        raise ValueError('LAB_NEUTRON_AGENT_TIMEOUT must be positive')
    deadline = time.monotonic() + timeout
    remaining = timeout
    missing = wanted
    while remaining > 0:
        agents = cloud.osc('network', 'agent', 'list', timeout=remaining)
        (directory / 'neutron-agents.json').write_text(json.dumps(agents, indent=2) + '\n')
        ready = set()
        for agent in agents:
            kind = agent.get('Agent Type') or agent.get('agent_type') or ''
            if 'ovn' in kind.lower():
                raise AssertionError('Unexpected OVN agent registered in the ML2/OVS lab')
            state = agent.get('State', agent.get('admin_state_up', agent.get('is_admin_state_up')))
            alive = agent.get('Alive', agent.get('alive', agent.get('is_alive')))
            if is_alive(alive) and str(state).strip().lower() in ('up', 'true', 'enabled'):
                ready.add(kind)
        missing = wanted - ready
        if not missing:
            return
        time.sleep(min(3, max(0, deadline - time.monotonic())))
        remaining = deadline - time.monotonic()
    raise TimeoutError(f'Neutron agents missing, down or disabled after {timeout}s: {sorted(missing)}')


def neutron(cloud, directory):
    wait_neutron_agents(cloud, directory)
    namespaces = execute(['sudo', 'ip', 'netns', 'list']).stdout
    (directory / 'network-namespaces.txt').write_text(namespaces)
    names = [line.split()[0] for line in namespaces.splitlines() if line.strip()]
    routers = [name for name in names if name.startswith('qrouter-')]
    if not routers or not any(name.startswith('qdhcp-') for name in names):
        raise AssertionError('Expected L3 qrouter and DHCP qdhcp namespaces; routed private networking is missing')
    route_evidence = []
    for namespace in routers:
        result = execute(['sudo', 'ip', 'netns', 'exec', namespace, 'ip', 'route', 'get', '1.1.1.1'], check=False)
        route_evidence.append({'namespace': namespace, 'returncode': result.returncode, 'route': result.stdout})
    (directory / 'router-routes.json').write_text(json.dumps(route_evidence, indent=2) + '\n')
    if not any(result['returncode'] == 0 for result in route_evidence):
        raise AssertionError('No L3 router namespace has an outbound route')
    print('OVS, L3, DHCP, and metadata agents are alive; router/DHCP namespaces and outbound route exist.', flush=True)
    return routers


def ssh_probe(namespace, address, key, script):
    prefix = ['sudo', 'ip', 'netns', 'exec', namespace] if namespace else []
    return execute(prefix + ['ssh', '-F', '/dev/null', '-i', str(key), '-o', 'BatchMode=yes',
                    '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=/dev/null',
                    '-o', 'ConnectTimeout=10', '-o', 'LogLevel=ERROR',
                    os.getenv('LAB_GUEST_USER', 'cirros') + '@' + address, script], timeout=65, check=False)


def vm_cycle(cloud, mod, profile, name, key_name, key_path, directory, routers):
    started = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    identifier = None
    selected = None
    try:
        # Ironic can release a node before Nova republishes its Placement
        # capacity. Positive deployment checks wait for that resource refresh.
        def placement_ready():
            candidates = cloud.candidates(profile)
            (directory / 'placement-before-create.json').write_text(
                json.dumps(candidates, indent=2) + '\n')
            return candidates
        mod.poll(placement_ready, lambda value: bool(value.get('allocation_requests')), timeout=180)
        identifier = cloud.create(profile, name, extra=['--key-name', key_name])
        selected = cloud.assert_active(identifier, profile)
        server = cloud.osc('server', 'show', identifier)
        network = os.getenv('LAB_NETWORK', 'private')
        addresses = server_addresses(server.get('addresses', {}), network)
        if not addresses:
            raise AssertionError(f'No IPv4 address on {network}; cannot prove guest login')
        # Router namespaces reach tenant fixed IPs even without a floating IP.
        # Also try the outer guest namespace for flat/provider-network setups.
        attempts = []
        def login():
            for namespace in [*routers, None]:
                for address in addresses:
                    result = ssh_probe(namespace, address, key_path,
                                       'set -eu; echo LAB_LOGIN_OK; uname -a; df -h /; ip addr; ip route')
                    attempts.append({'namespace': namespace, 'address': address,
                                     'returncode': result.returncode, 'stderr': result.stderr[-500:]})
                    (directory / 'ssh-attempts.json').write_text(json.dumps(attempts, indent=2) + '\n')
                    if result.returncode == 0 and 'LAB_LOGIN_OK' in result.stdout:
                        return namespace, address, result.stdout
            return None
        namespace, address, output = mod.poll(login, bool, timeout=int(os.getenv('LAB_SSH_TIMEOUT', '600')), interval=10)
        (directory / 'ssh-login.txt').write_text(output)
        metadata = ssh_probe(namespace, address, key_path,
                             'wget -q -T 15 -O - http://169.254.169.254/openstack/latest/meta_data.json')
        if metadata.returncode != 0:
            raise AssertionError('Guest could not fetch Nova metadata')
        document = json.loads(metadata.stdout)
        if document.get('uuid') != identifier:
            raise AssertionError('Guest metadata UUID differs from the deployed Nova server')
        (directory / 'metadata.json').write_text(json.dumps(document, indent=2) + '\n')
        outbound = ssh_probe(namespace, address, key_path,
                             'wget -q -T 20 -O /dev/null http://example.com && echo LAB_OUTBOUND_OK')
        if outbound.returncode or 'LAB_OUTBOUND_OK' not in outbound.stdout:
            raise AssertionError('Guest outbound HTTP/DNS test failed')
        # Keep complete logs privately; only evaluate this node's records.
        journal = execute(['sudo', 'journalctl', '--since', started, '--no-pager', '-o', 'short-iso',
                           '-u', 'devstack@ir*'], timeout=60).stdout
        (directory / 'ironic-journal.txt').write_text(journal)
        node_lines = '\n'.join(line for line in journal.splitlines() if selected in line)
        evidence = deployment_evidence(node_lines)
        summary = {'server': identifier, 'node': selected, 'profile': profile, 'ssh': True, 'metadata': True,
                   'outbound_http': True, **evidence}
        (directory / 'result.json').write_text(json.dumps(summary, indent=2) + '\n')
        if not all(evidence.values()):
            raise AssertionError(f'Guest login succeeded, but IPA/image-write log evidence is incomplete: {evidence}; inspect ironic-journal.txt')
        print(json.dumps(summary, indent=2), flush=True)
    finally:
        if identifier:
            try:
                if selected is None:
                    associated = next((node for node in cloud.node_list()
                                       if node.get('instance_uuid') == identifier), None)
                    selected = associated['uuid'] if associated else None
            finally:
                cloud.osc('server', 'delete', identifier, '--wait', output=False)
                mod.poll(lambda: cloud.placement(f'/allocations/{identifier}')['allocations'],
                         lambda value: not value, timeout=180)
        if selected:
            mod.poll(lambda: cloud.node(selected), lambda value: value['provision_state'] == 'available'
                     and not value.get('instance_uuid'), timeout=cloud.timeout)


def vm_boot(cloud, mod, directory, cycles, profiles=('a100', 'h100')):
    if cloud.backend != 'vm':
        raise ValueError('Real boot/login checks require --backend vm')
    routers = neutron(cloud, directory)
    suffix = uuid.uuid4().hex[:10]
    key_name = 'lab-boot-' + suffix
    with tempfile.TemporaryDirectory(prefix='lab-boot-') as temporary:
        key = Path(temporary) / 'id_rsa'
        execute(['ssh-keygen', '-q', '-t', 'rsa', '-b', '2048', '-N', '', '-f', str(key)])
        cloud.osc('keypair', 'create', key_name, '--public-key', str(key) + '.pub')
        try:
            for cycle in range(1, cycles + 1):
                for profile in profiles:
                    target = directory / f'{profile}-cycle-{cycle}'
                    target.mkdir(mode=0o700)
                    vm_cycle(cloud, mod, profile, f'{key_name}-{profile}-{cycle}',
                             key_name, key, target, routers)
        finally:
            cloud.osc('keypair', 'delete', key_name, output=False)
    print(f'Real VM deployment, login, metadata, outbound networking, and cleanup passed for {cycles} cycle(s) per profile: {", ".join(profiles)}.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=['fake', 'vm'], default='fake')
    parser.add_argument('command', choices=['horizon', 'network', 'vm-boot', 'all'])
    parser.add_argument('--cycles', type=int, default=2)
    parser.add_argument('--profile', choices=['a100', 'h100', 'mi350p'],
                        help='check only this VM profile; default checks all configured GPU profiles')
    args = parser.parse_args()
    if args.cycles < 1:
        parser.error('--cycles must be positive')
    directory = Path(os.getenv('LAB_EVIDENCE_DIR', '/opt/stack/lab-state/acceptance')) / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6])
    directory.mkdir(parents=True, mode=0o700)
    os.chmod(directory, 0o700)
    print(f'Acceptance evidence: {directory}', flush=True)
    mod = cloud_module()
    cloud = mod.Cloud(args.backend)
    if args.command in ('horizon', 'all'):
        horizon(directory)
    if args.command in ('network', 'all'):
        neutron(cloud, directory)
    if args.command == 'vm-boot' or args.command == 'all' and args.backend == 'vm':
        profiles = (args.profile,) if args.profile else mod.gpu_profiles(args.backend)
        vm_boot(cloud, mod, directory, args.cycles, profiles=profiles)


if __name__ == '__main__':
    main()
