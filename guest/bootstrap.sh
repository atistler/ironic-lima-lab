#!/usr/bin/env bash
# Run as root inside the Lima Linux guest. Never run this on macOS.
set -euo pipefail
backend=${1:-${LAB_BACKEND:-fake}}
case "$backend" in fake|vm) ;; *) echo 'backend must be fake or vm' >&2; exit 2;; esac
[[ $(uname -s) == Linux && $(uname -m) == aarch64 ]] || { echo 'Requires the ARM64 Linux lab guest' >&2; exit 2; }
[[ $EUID == 0 ]] || { echo 'Run bootstrap as root' >&2; exit 2; }
export DEBIAN_FRONTEND=noninteractive
state=/opt/stack/lab-state
install -d -m 0750 "$state"
exec > >(tee -a "$state/bootstrap.log") 2>&1
bootstrap_log_pid=$!
trap 'result=$?; trap - EXIT; kill "$bootstrap_log_pid" 2>/dev/null || true; exit "$result"' EXIT
id stack >/dev/null 2>&1 || useradd -m -d /opt/stack -s /bin/bash stack
# Privsep drops DAC capabilities before dynamically importing source modules.
# Its root user therefore needs ordinary traversal permission on this path.
chmod 0755 /opt/stack
printf 'stack ALL=(ALL) NOPASSWD: ALL\n' > /etc/sudoers.d/90-ironic-lab
chmod 0440 /etc/sudoers.d/90-ironic-lab
# DevStack enables its units independently under multi-user.target. Ordering
# just the resume unit leaves RPC workers racing RabbitMQ's first startup.
# Wants preserves that ordering without stopping every API when an unattended
# package update restarts MySQL; OpenStack reconnects to its dependencies.
install -d /etc/systemd/system/devstack@.service.d
cat > /etc/systemd/system/devstack@.service.d/lab-dependencies.conf <<'EOF'
[Unit]
Wants=network-online.target mysql.service rabbitmq-server.service openvswitch-switch.service
After=network-online.target mysql.service rabbitmq-server.service openvswitch-switch.service
EOF
systemctl daemon-reload
if [[ -f "$state/installed" ]]; then
    [[ $(cat "$state/backend") == "$backend" ]] || { echo 'Backend change refused'; exit 2; }
fi
# Direct guest invocations reuse saved runtime values; host environment wins.
if [[ -f "$state/runtime.env" ]]; then
    while IFS='=' read -r key value; do
        case "$key" in
            LAB_ACCELERATOR) LAB_ACCELERATOR=${LAB_ACCELERATOR:-$value} ;;
            LAB_NODE_COUNT) LAB_NODE_COUNT=${LAB_NODE_COUNT:-$value} ;;
            LAB_DEPLOY_TIMEOUT) LAB_DEPLOY_TIMEOUT=${LAB_DEPLOY_TIMEOUT:-$value} ;;
        esac
    done < "$state/runtime.env"
fi
export LAB_ACCELERATOR=${LAB_ACCELERATOR:-auto}
export LAB_NODE_COUNT=${LAB_NODE_COUNT:-2}
if [[ -z ${LAB_DEPLOY_TIMEOUT:-} ]]; then
    if [[ $LAB_ACCELERATOR == tcg ]]; then export LAB_DEPLOY_TIMEOUT=7200
    else export LAB_DEPLOY_TIMEOUT=2400; fi
fi
[[ $LAB_DEPLOY_TIMEOUT =~ ^[1-9][0-9]*$ && $LAB_NODE_COUNT =~ ^[1-9][0-9]*$ ]] || { echo 'Invalid runtime limits'; exit 2; }
case "$LAB_ACCELERATOR" in auto|kvm|tcg) ;; *) echo 'Unknown accelerator'; exit 2;; esac
printf 'LAB_ACCELERATOR=%s\nLAB_NODE_COUNT=%s\nLAB_DEPLOY_TIMEOUT=%s\n' "$LAB_ACCELERATOR" "$LAB_NODE_COUNT" "$LAB_DEPLOY_TIMEOUT" > "$state/runtime.env.tmp"
chown stack:stack "$state" "$state/runtime.env.tmp"
chmod 0640 "$state/runtime.env.tmp"
mv "$state/runtime.env.tmp" "$state/runtime.env"
if [[ -f "$state/installed" ]]; then
    [[ $(cat "$state/backend") == "$backend" ]] || { echo 'Backend change refused'; exit 2; }
    deadline_pending=$state/ironic-deadline-restart-pending
    python3 /opt/ironic-lab/runtime_config.py /etc/ironic/ironic.conf "$LAB_DEPLOY_TIMEOUT" --pending "$deadline_pending"
    # DevStack service units persist across VM stops; start dependencies first.
    bash /opt/ironic-lab/resume.sh
    if [[ -f $deadline_pending ]]; then
        systemctl restart devstack@ir-cond.service
        rm "$deadline_pending"
    fi
    python3 /opt/ironic-lab/tune-services.py
    echo 'Existing stack resumed; source and data retained.'
    exit 0
fi
# A failed stack.sh can leave API workers connected to databases that the next
# attempt recreates. Stop them before retrying the incomplete installation.
systemctl stop 'devstack@*'
apt-get update
apt-get install -y git sudo python3-venv python3-pip curl ca-certificates jq net-tools openssh-client
chown stack:stack /opt/stack "$state"
if [[ ! -d /opt/stack/devstack/.git ]]; then
    sudo -u stack -H git clone --depth 1 --branch stable/2026.2 https://github.com/openstack/devstack.git /opt/stack/devstack
fi
if [[ ! -d /opt/stack/ironic/.git ]]; then
    sudo -u stack -H git clone --depth 1 --branch stable/2026.2 https://github.com/openstack/ironic.git /opt/stack/ironic
fi
chown -R stack:stack /opt/stack/devstack /opt/stack/ironic
# The2026.2 plugin's generic package lists still include x86-only bootloaders.
# Adjust package data for ARM64, preserving an auditable diff alongside commits.
python3 - <<'PY'
from pathlib import Path
paths = [Path('/opt/stack/ironic/devstack/files/bindep.txt'),
         Path('/opt/stack/devstack/files/debs/baremetal')]
for path in paths:
    lines = path.read_text().splitlines()
    lines = [line.replace('grub-efi-amd64-signed', 'grub-efi-arm64-signed')
             .replace('ovmf [platform:dpkg]', 'qemu-efi-aarch64 [platform:dpkg]')
             for line in lines if line.strip() != 'syslinux']
    path.write_text('\n'.join(lines) + '\n')
# ARM64+KVM otherwise renders two <cpu> elements (host-passthrough plus A53).
template = Path('/opt/stack/ironic/devstack/tools/ironic/templates/vm.xml')
text = template.read_text().replace(
    "{% if arch == 'aarch64' %}\n    <cpu mode='custom'",
    "{% if arch == 'aarch64' and engine != 'kvm' %}\n    <cpu mode='custom'")
template.write_text(text)
# The ARM TFTP path needs network GRUB, whose prefix is /grub. The disk
# binary searches /EFI/ubuntu and cannot find Ironic's common PXE config.
plugin = Path('/opt/stack/ironic/devstack/lib/ironic')
text = plugin.read_text()
original = 'update_loader_copy_paths "grubaa64.efi:$IRONIC_GRUB2_FILE"'
patched = 'update_loader_copy_paths "grubaa64.efi:$IRONIC_GRUB2_NETWORK_FILE"'
if original not in text and patched not in text:
    raise RuntimeError('ARM64 GRUB loader source changed; review the network loader patch')
text = text.replace(original, patched)
# The plugin's git:// transport can hang on networks blocking port 9418.
# Its required release candidate is a named tag, so HTTPS can be shallow.
original_dnsmasq = 'git clone git://thekelleys.org.uk/dnsmasq.git $DNSMASQ_DIR'
patched_dnsmasq = 'git clone --depth 1 --branch v2.91rc5 https://thekelleys.org.uk/git/dnsmasq.git $DNSMASQ_DIR'
if original_dnsmasq not in text and patched_dnsmasq not in text:
    raise RuntimeError('dnsmasq clone source changed; review the HTTPS transport patch')
text = text.replace(original_dnsmasq, patched_dnsmasq)
# An incomplete stack retry may reinstall distro packages over make install.
text = text.replace('if [[ -f /opt/stack/.patched-dnsmasq ]]; then',
                    'if [[ -f /opt/stack/.patched-dnsmasq ]] && dnsmasq --version | grep -Fq "Dnsmasq version 2.91rc5"; then')
if 'git rev-parse HEAD > /opt/stack/lab-state/dnsmasq-commit' not in text:
    text = text.replace('git checkout v2.91rc5\n',
                        'git checkout v2.91rc5\n            git rev-parse HEAD > /opt/stack/lab-state/dnsmasq-commit\n')
plugin.write_text(text)
PY
sudo -u stack git -C /opt/stack/ironic diff > "$state/ironic-arm64.patch"
sudo -u stack git -C /opt/stack/devstack diff > "$state/devstack-arm64.patch"
if [[ ! -f "$state/credentials" ]]; then
    umask 077
    password=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
    printf 'ADMIN_PASSWORD=%s\nDATABASE_PASSWORD=%s\nRABBIT_PASSWORD=%s\nSERVICE_PASSWORD=%s\n' "$password" "$password" "$password" "$password" > "$state/credentials"
fi
# shellcheck disable=SC1091
source "$state/credentials"
host_ip=$(ip -4 route get 1.1.1.1 | awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}')
export LAB_BACKEND=$backend LAB_HOST_IP=$host_ip LAB_STATE=$state
if [[ $backend == vm ]]; then
    apt-get install -y qemu-system-arm qemu-efi-aarch64 libvirt-daemon-system libvirt-clients
    systemctl start libvirtd
    case ${LAB_ACCELERATOR:-auto} in
        auto|kvm)
            [[ -c /dev/kvm ]] || { echo 'Nested KVM is unavailable. M1/M2 require --accelerator tcg (slow).'; exit 2; }
            export LAB_LIBVIRT_TYPE=kvm
            ;;
        tcg) export LAB_LIBVIRT_TYPE=qemu ;;
        *) echo 'Unknown accelerator'; exit 2 ;;
    esac
    # Query the actual hypervisor, not just the CPU model or device existence.
    virsh -c qemu:///system domcapabilities --arch aarch64 --machine virt --virttype "$LAB_LIBVIRT_TYPE" > "$state/libvirt-capabilities.xml"
    usermod -aG libvirt,kvm stack
    # Upstream does not publish stable-2026.2 ARM64 IPA binaries. Resolve the
    # published ARM64 build once, preserve its checksums/manifests, and verify
    # every byte. Retries reuse this lock and never silently select a new build.
    image_dir=$state/ipa
    install -d -o stack -g stack "$image_dir"
    image_base=https://tarballs.opendev.org/openstack/ironic-python-agent-builder/dib/files
    if [[ ! -f "$image_dir/SHA256SUMS" ]]; then
        curl --retry 3 --max-time 120 -fLsS "$image_base/ipa-debian-arm64-master.sha256" -o "$image_dir/SHA256SUMS.tmp"
        mv "$image_dir/SHA256SUMS.tmp" "$image_dir/SHA256SUMS"
        for manifest in dib-manifest-git-ipa-debian-arm64-master dib-manifest-dpkg-ipa-debian-arm64-master dib_arguments dib_environment; do
            curl --retry 3 --max-time 120 -fLsS "$image_base/ipa-debian-arm64-master.d/dib-manifests/$manifest" -o "$image_dir/$manifest"
        done
        date -u +%FT%TZ > "$image_dir/resolved-at"
    fi
    for suffix in kernel initramfs; do
        artifact=ipa-debian-arm64-master.$suffix
        if [[ ! -f "$image_dir/$artifact" ]]; then
            curl --retry 3 --max-time 1200 -fLsS "$image_base/$artifact" -o "$image_dir/$artifact.partial"
            mv "$image_dir/$artifact.partial" "$image_dir/$artifact"
        fi
    done
    (cd "$image_dir"; sha256sum --check SHA256SUMS)
    chown -R stack:stack "$image_dir"
    export LAB_IPA_DIR=$image_dir
fi
export ADMIN_PASSWORD DATABASE_PASSWORD RABBIT_PASSWORD SERVICE_PASSWORD
bash /opt/ironic-lab/configure.sh > /opt/stack/devstack/local.conf
chmod 0600 /opt/stack/devstack/local.conf
chown stack:stack /opt/stack/devstack/local.conf "$state/credentials"
printf '%s\n' "$backend" > "$state/backend"
chown stack:stack "$state/backend"
# Resolution is saved before installation, and branch updates are disabled on retries.
sudo -u stack -H bash -c 'cd /opt/stack/devstack; ./stack.sh'
# Horizon's upstream default is three processes and ten threads; this lab needs one.
python3 - <<'PY'
from pathlib import Path
for conf in Path('/etc/apache2/sites-available').glob('*horizon*'):
    text = conf.read_text().replace('processes=3 threads=10', 'processes=1 threads=4')
    conf.write_text(text)
PY
systemctl reload apache2
cat > /etc/systemd/system/ironic-lab-resume.service <<'EOF'
[Unit]
Description=Restore Ironic lab NAT and management route
After=network-online.target mysql.service rabbitmq-server.service openvswitch-switch.service
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/bin/bash /opt/ironic-lab/resume.sh
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable ironic-lab-resume.service
find /opt/stack -maxdepth 2 -name .git -type d -print0 | while IFS= read -r -d '' gitdir; do
    printf '%s %s\n' "$(basename "$(dirname "$gitdir")")" "$(sudo -u stack git -C "$(dirname "$gitdir")" rev-parse HEAD)"
done > "$state/source-commits.txt"
find /opt/stack/devstack/files -maxdepth 1 -type f \( -name '*.img' -o -name '*.qcow2' -o -name '*.kernel' -o -name '*.initramfs' \) -exec sha256sum {} + > "$state/image-checksums.txt"
/opt/stack/data/venv/bin/pip freeze > "$state/python-packages.txt"
date -u +%FT%TZ > "$state/installed"
chown -R stack:stack "$state"
bash /opt/ironic-lab/resume.sh
python3 /opt/ironic-lab/tune-services.py
echo 'DevStack installation complete.'
