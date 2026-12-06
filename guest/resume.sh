#!/usr/bin/env bash
# Recreate transient Linux bridge addresses and NAT after an outer-VM reboot.
set -euo pipefail
[[ -f /opt/stack/lab-state/installed ]] || exit 0
# DevStack serves TFTP through xinetd. The package's standalone daemon must
# not compete for UDP 69 on the next boot.
if [[ -f /etc/xinetd.d/tftp ]] && systemctl is-enabled --quiet xinetd &&
    grep -Eq '^[[:space:]]*disable[[:space:]]*=[[:space:]]*no[[:space:]]*$' /etc/xinetd.d/tftp; then
    systemctl disable --now tftpd-hpa
    # Disabling a generated SysV unit can unload it. Only a failed unit needs
    # resetting; reset-failed on an unloaded unit otherwise aborts this script.
    if systemctl is-failed --quiet tftpd-hpa; then
        systemctl reset-failed tftpd-hpa
    fi
fi
systemctl start mysql rabbitmq-server openvswitch-switch apache2
# Inactive units can be unloaded from systemd's cache. A start glob only
# matches loaded units, so enumerate the installed unit files explicitly.
mapfile -t units < <(systemctl list-unit-files 'devstack@*.service' --no-legend --no-pager |
    awk '{print $1}')
(( ${#units[@]} > 0 )) || { echo 'No installed DevStack units found.' >&2; exit 1; }
systemctl start "${units[@]}"
if [[ $(cat /opt/stack/lab-state/backend) == vm ]]; then
    # Linux veth links disappear on reboot, while their OVSDB records remain.
    # ML2 may allocate a new local VLAN, so use the live DHCP tap's tag.
    tag=
    for attempt in $(seq 1 60); do
        network=$(timeout 30 sudo -u stack -H bash -lc \
            'cd /opt/stack; . /opt/ironic-lab/cloud.sh; openstack network show private -f value -c id' 2>/dev/null) || network=
        if [[ -n $network ]]; then
            tap=$(ip netns exec "qdhcp-$network" ip -o link show 2>/dev/null |
                awk -F': ' '/: tap/ {split($2, names, "@"); print names[1]; exit}') || tap=
            if [[ -n $tap ]]; then
                tag=$(ovs-vsctl --if-exists get Port "$tap" tag 2>/dev/null) || tag=
                [[ $tag =~ ^[0-9]+$ ]] && (( tag > 0 && tag < 4095 )) && break
            fi
        fi
        tag=
        sleep 2
    done
    [[ -n $tag ]] || { echo 'Private DHCP tap VLAN did not become ready.' >&2; exit 1; }
    ovs-vsctl br-exists brbm
    if ! ip link show ovs-tap >/dev/null 2>&1 || ! ip link show brbm-tap >/dev/null 2>&1; then
        ip link delete ovs-tap 2>/dev/null || true
        ip link delete brbm-tap 2>/dev/null || true
        ip link add brbm-tap type veth peer name ovs-tap
    fi
    for link in brbm br-int brbm-tap ovs-tap; do ip link set "$link" up; done
    ovs-vsctl --may-exist add-port br-int ovs-tap
    ovs-vsctl set Port ovs-tap "tag=$tag"
    ovs-vsctl --may-exist add-port brbm brbm-tap
fi
sysctl -qw net.ipv4.ip_forward=1
ip link set br-ex up
ip address replace 172.24.4.1/24 dev br-ex
uplink=$(ip -4 route show default | awk 'NR==1 {print $5}')
iptables -t nat -C POSTROUTING -s 172.24.4.0/24 -o "$uplink" -j MASQUERADE 2>/dev/null ||
    iptables -t nat -A POSTROUTING -s 172.24.4.0/24 -o "$uplink" -j MASQUERADE
# A route through the Neutron router also makes SSH to backing nodes possible.
for attempt in $(seq 1 60); do
    # Select the router attached to this lab network, never another tenant's.
    router_ids=$(timeout 30 sudo -u stack -H bash -lc \
        'cd /opt/stack; . /opt/ironic-lab/cloud.sh; set -o pipefail; openstack port list --network private --device-owner network:router_interface -f value -c ID | while read -r port; do openstack port show "$port" -f value -c device_id || exit; done' 2>/dev/null | sort -u) || router_ids=
    router=
    if [[ -n $router_ids && $router_ids != *$'\n'* ]]; then
        router="qrouter-$router_ids"
    fi
    if [[ -n $router ]]; then
        gateway=$(ip netns exec "$router" ip -4 route get 8.8.8.8 2>/dev/null |
            awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}') || gateway=
        if [[ -n $gateway ]]; then
            # DevStack's initial install loads these modules and adds this raw
            # rule. Both disappear on reboot; NAT otherwise breaks TFTP's
            # server-selected UDP data port after a successful DHCP reply.
            if [[ $(cat /opt/stack/lab-state/backend) == vm ]]; then
                modprobe nf_conntrack_tftp
                modprobe nf_nat_tftp
                ip netns exec "$router" iptables -t raw -C PREROUTING -p udp --dport 69 -j CT --helper tftp 2>/dev/null ||
                    ip netns exec "$router" iptables -t raw -A PREROUTING -p udp --dport 69 -j CT --helper tftp
            fi
            ip route replace 10.42.0.0/24 via "$gateway"
            exit 0
        fi
    fi
    sleep 2
done
echo 'Neutron router did not become ready after reboot.' >&2
exit 1
