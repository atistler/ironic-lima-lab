#!/usr/bin/env bash
# DevStack local.conf renderer, called by bootstrap with private credentials.
set -euo pipefail
if [[ -z ${LAB_DEPLOY_TIMEOUT:-} ]]; then
    if [[ ${LAB_ACCELERATOR:-auto} == tcg ]]; then LAB_DEPLOY_TIMEOUT=7200
    else LAB_DEPLOY_TIMEOUT=2400; fi
fi
LAB_DNS_SERVER=${LAB_DNS_SERVER:-$(awk '$1 == "nameserver" && $2 !~ /^127\./ && $2 != "::1" {print $2; exit}' /run/systemd/resolve/resolv.conf /etc/resolv.conf 2>/dev/null || true)}
: "${LAB_DNS_SERVER:?A non-loopback upstream DNS server is required for Neutron namespaces}"
cat <<EOF
[[local|localrc]]
DEST=/opt/stack
DATA_DIR=/opt/stack/data
HOST_IP=${LAB_HOST_IP:?}
GIT_BASE=https://github.com
GIT_DEPTH=1
GIT_TIMEOUT=600
TARGET_BRANCH=stable/2026.2
RECLONE=False
OFFLINE=False
USE_SYSTEMD=True
API_WORKERS=1
WSGI_MODE=uwsgi
GLOBAL_VENV=True
ADMIN_PASSWORD=${ADMIN_PASSWORD:?}
DATABASE_PASSWORD=${DATABASE_PASSWORD:?}
RABBIT_PASSWORD=${RABBIT_PASSWORD:?}
SERVICE_PASSWORD=${SERVICE_PASSWORD:?}
LOGFILE=/opt/stack/logs/stack.sh.log
LOGDAYS=7
VERBOSE=True
ENABLED_SERVICES=key,g-api,c-api,c-sch,c-vol,c-bak,n-api,n-api-meta,n-cond,n-sch,n-cpu,placement-api,neutron-api,q-agt,q-dhcp,q-l3,q-meta,mysql,rabbit,horizon,ir-api,ir-cond
disable_service ovn-controller ovn-northd neutron-ovn-agent n-novnc tempest c-bak
enable_plugin ironic https://github.com/openstack/ironic stable/2026.2
VIRT_DRIVER=ironic
LIBVIRT_TYPE=${LAB_LIBVIRT_TYPE:-kvm}
Q_AGENT=openvswitch
Q_ML2_PLUGIN_MECHANISM_DRIVERS=openvswitch
Q_ML2_PLUGIN_TYPE_DRIVERS=flat,vlan,vxlan
Q_ML2_TENANT_NETWORK_TYPE=vxlan
Q_USE_SECGROUP=False
NEUTRON_PORT_SECURITY=False
Q_DVR_MODE=legacy
Q_USE_PROVIDERNET_FOR_PUBLIC=True
PUBLIC_PHYSICAL_NETWORK=public
PUBLIC_BRIDGE=br-ex
FLOATING_RANGE=172.24.4.0/24
PUBLIC_NETWORK_GATEWAY=172.24.4.1
FIXED_RANGE=10.42.0.0/24
IPV4_ADDRS_SAFE_TO_USE=10.42.0.0/24
IP_VERSION=4
VOLUME_BACKING_FILE_SIZE=5G
CINDER_BACKING_FILE_SIZE=5G
CINDER_LVM_TYPE=thin
SWIFT_ENABLE_TEMPURLS=True
INSTALL_TEMPEST=False
DOWNLOAD_DEFAULT_IMAGES=False
IMAGE_URLS=https://download.cirros-cloud.net/0.6.3/cirros-0.6.3-aarch64-disk.img
DEFAULT_INSTANCE_TYPE=baremetal
IRONIC_HW_ARCH=aarch64
IRONIC_BOOT_MODE=uefi
IRONIC_DEFAULT_RESOURCE_CLASS=baremetal
IRONIC_DEFAULT_TRAITS=
IRONIC_AUTOMATED_CLEAN_ENABLED=False
IRONIC_BUILD_DEPLOY_RAMDISK=False
IRONIC_DEPLOY_LOGS_COLLECT=always
IRONIC_VM_LOG_DIR=/opt/stack/logs/ironic-bm-logs
EOF
if [[ $LAB_BACKEND == fake ]]; then
cat <<'EOF'
IRONIC_BAREMETAL_BASIC_OPS=False
IRONIC_VM_COUNT=0
IRONIC_ENABLE_TFTP=False
IRONIC_ENABLED_HARDWARE_TYPES=fake-hardware
IRONIC_DEPLOY_DRIVER=fake-hardware
IRONIC_ENABLED_BOOT_INTERFACES=fake
IRONIC_ENABLED_DEPLOY_INTERFACES=fake
IRONIC_ENABLED_MANAGEMENT_INTERFACES=fake
IRONIC_ENABLED_POWER_INTERFACES=fake
IRONIC_ENABLED_NETWORK_INTERFACES=noop
IRONIC_DEFAULT_NETWORK_INTERFACE=noop
IRONIC_NETWORK_INTERFACE=noop
IRONIC_DEFAULT_BOOT_INTERFACE=fake
IRONIC_DEFAULT_DEPLOY_INTERFACE=fake
IRONIC_DEFAULT_MANAGEMENT_INTERFACE=fake
IRONIC_DEFAULT_POWER_INTERFACE=fake
EOF
else
cat <<EOF
IRONIC_BAREMETAL_BASIC_OPS=True
IRONIC_VM_COUNT=${LAB_NODE_COUNT:-2}
IRONIC_VM_ENGINE=${LAB_LIBVIRT_TYPE:-kvm}
IRONIC_VM_SPECS_CPU=1
IRONIC_VM_SPECS_RAM=${LAB_NODE_MEMORY:-4096}
IRONIC_VM_SPECS_DISK=5
IRONIC_VM_VOLUME_COUNT=1
IRONIC_VM_INTERFACE_COUNT=1
IRONIC_ENABLED_HARDWARE_TYPES=redfish
IRONIC_DEPLOY_DRIVER=redfish
IRONIC_ENABLED_MANAGEMENT_INTERFACES=redfish
IRONIC_ENABLED_POWER_INTERFACES=redfish
IRONIC_ENABLED_BOOT_INTERFACES=pxe,ipxe,redfish-virtual-media
IRONIC_DEFAULT_BOOT_INTERFACE=pxe
IRONIC_TTY_DEV=ttyAMA0,115200
IRONIC_IPXE_ENABLED=False
IRONIC_UEFI_BOOT_LOADER=grub2
IRONIC_ENABLED_DEPLOY_INTERFACES=direct,ramdisk
IRONIC_DEFAULT_DEPLOY_INTERFACE=direct
IRONIC_ENABLED_NETWORK_INTERFACES=flat,noop
IRONIC_DEFAULT_NETWORK_INTERFACE=flat
IRONIC_NETWORK_INTERFACE=flat
IRONIC_AGENT_IMAGE_DOWNLOAD_SOURCE=http
IRONIC_DIB_RAMDISK_OS=debian-arm64
IRONIC_DEPLOY_KERNEL=${LAB_IPA_DIR:-/opt/stack/lab-state/ipa}/ipa-debian-arm64-master.kernel
IRONIC_DEPLOY_RAMDISK=${LAB_IPA_DIR:-/opt/stack/lab-state/ipa}/ipa-debian-arm64-master.initramfs
IRONIC_CALLBACK_TIMEOUT=${LAB_DEPLOY_TIMEOUT:-2400}
IRONIC_BOOT_MODE=uefi
FORCE_CONFIG_DRIVE=False
IRONIC_GRUB2_SHIM_FILE=/usr/lib/shim/shimaa64.efi.signed
IRONIC_GRUB2_FILE=/usr/lib/grub/arm64-efi-signed/grubaa64.efi.signed
IRONIC_GRUB2_NETWORK_FILE=/usr/lib/grub/arm64-efi-signed/grubnetaa64.efi.signed
EOF
if (( ${LAB_NODE_MEMORY:-4096} <= 2048 )); then
    # Avoid the initial tmpfs root's size limit while expanding the DIB IPA.
    # This does not reduce the RAM occupied by IPA or establish a viable size.
    echo 'IRONIC_EXTRA_PXE_PARAMS=rootfstype=ramfs'
fi
fi
cat <<EOF

[[post-config|\$NOVA_CONF]]
[DEFAULT]
metadata_workers=1
[conductor]
workers=1
[database]
max_pool_size=3
max_overflow=2
[api_database]
max_pool_size=3
max_overflow=2

[[post-config|\$IRONIC_CONF_FILE]]
[DEFAULT]
api_workers=1
[conductor]
workers_pool_size=16
sync_power_state_workers=2
periodic_max_workers=2
reserved_workers_pool_percentage=0
[pxe]
uefi_pxe_bootfile_name=bootaa64.efi
[database]
max_pool_size=3
max_overflow=2

[[post-config|\$NEUTRON_CONF]]
[DEFAULT]
api_workers=1
rpc_workers=1
rpc_state_report_workers=0
[database]
max_pool_size=3
max_overflow=2

[[post-config|\$CINDER_CONF]]
[DEFAULT]
osapi_volume_workers=1
[database]
max_pool_size=3
max_overflow=2

[[post-config|\$GLANCE_API_CONF]]
[DEFAULT]
workers=1
[database]
max_pool_size=3
max_overflow=2
EOF
cat <<EOF

[[post-config|\$Q_DHCP_CONF_FILE]]
[DEFAULT]
dnsmasq_local_resolv=False
dnsmasq_dns_servers=$LAB_DNS_SERVER
EOF
