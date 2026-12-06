"""Exercise reboot recovery without touching host services."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class ResumeTests(unittest.TestCase):
    def test_unloaded_disabled_tftp_does_not_abort_service_startup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'installed').touch()
            (root / 'tftp').write_text('disable = no\n')
            systemctl = root / 'systemctl'
            systemctl.write_text('''#!/bin/sh
case "$1" in
  is-enabled|disable) exit 0 ;;
  is-failed|reset-failed) exit 1 ;;
  start) echo REACHED_SERVICE_START; exit 77 ;;
  *) exit 99 ;;
esac
''')
            systemctl.chmod(0o755)
            source = (Path(__file__).resolve().parents[1] / 'guest/resume.sh').read_text()
            source = source.replace('/opt/stack/lab-state/installed', str(root / 'installed'))
            source = source.replace('/etc/xinetd.d/tftp', str(root / 'tftp'))
            result = subprocess.run(['bash', '-c', source], text=True, capture_output=True,
                                    env={**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH']})
            self.assertIn('REACHED_SERVICE_START', result.stdout, result.stderr)
            self.assertEqual(result.returncode, 77)

    def test_route_uses_router_attached_to_private_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for command, body in {
                'sudo': 'echo lab-router',
                'modprobe': 'exit 0',
                'ip': '''case "$*" in
  'netns list') echo qrouter-unrelated; echo qrouter-lab-router ;;
  'netns exec qrouter-lab-router ip -4 route get 8.8.8.8') echo '8.8.8.8 via 172.24.4.1 src 172.24.4.27' ;;
  'route replace 10.42.0.0/24 via 172.24.4.27') echo CORRECT_LAB_ROUTE ;;
  'netns exec qrouter-lab-router iptables -t raw -C PREROUTING -p udp --dport 69 -j CT --helper tftp') exit 1 ;;
  'netns exec qrouter-lab-router iptables -t raw -A PREROUTING -p udp --dport 69 -j CT --helper tftp') echo TFTP_RESTORED ;;
  *) exit 99 ;;
esac''',
            }.items():
                path = root / command
                path.write_text('#!/bin/sh\n' + body + '\n')
                path.chmod(0o755)
            source = (Path(__file__).resolve().parents[1] / 'guest/resume.sh').read_text()
            source = source[source.index('# A route through'):]
            for backend in ('fake', 'vm'):
                with self.subTest(backend=backend):
                    script = source.replace('$(cat /opt/stack/lab-state/backend)', backend)
                    result = subprocess.run(['bash', '-euo', 'pipefail', '-c', script], text=True,
                                            capture_output=True,
                                            env={**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH']})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('CORRECT_LAB_ROUTE', result.stdout)
                    self.assertEqual('TFTP_RESTORED' in result.stdout, backend == 'vm')
