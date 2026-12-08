# DevStack Ironic scheduling lab on Lima

Status: approved by the user; implementation and deployment validation in progress.

## Purpose

Run real Nova, Placement, and Ironic locally to test how flavors and required
traits select bare-metal nodes. Support either simulated hardware or backing
virtual machines, without changing the scheduling model. GPU descriptions are
metadata: neither backend supplies GPU devices or GPU execution.
Backing VMs exist only for provisioning tests and interactive login/exploration;
they will run no workloads. Minimize their CPU, disk, and verified RAM needs.

## Selected interface

Provide `./lab up --backend fake` and `./lab up --backend vm`. The default is
`fake`. Use separate Lima instances named `ironic-fake` and `ironic-vm` so mode
selection never converts nodes or erases another experiment. Only one backend
should run at a time on the current 24 GiB Mac. Report competing VMs and resource
pressure; never stop unrelated VMs automatically.

Provide backend-qualified `status`, `shell`, `openstack`, `seed`, `candidates`,
`verify`, `logs`, and `down` commands. `down` stops the selected VM and retains
its disks. Do not implement automatic destruction as part of this first lab.
Document example flavor, server create/delete, allocation, and node commands.

## Common environment

Ubuntu 24.04 ARM64 in Lima VZ. Both backends include Keystone, Glance, Cinder,
Horizon, Neutron with OVS, Placement, Nova API/scheduler/conductor/compute,
Ironic API/conductor, and their database/messaging dependencies. Nova uses the
Ironic virt driver. Glance provides image upload, catalog, and download.
Cinder includes its API, scheduler, and volume service with persistent storage
inside the Lima guest; provision an initial 20 GiB volume storage budget and
account for this in disk preflight. Horizon provides browser access to images,
volumes, flavors, and Nova servers through a loopback-only host forward.
Document the dashboard URL and credential retrieval without committing secrets.
In both backends, use Neutron ML2 with the Open vSwitch mechanism driver and
the neutron-openvswitch-agent, neutron-l3-agent, neutron-dhcp-agent, and
neutron-metadata-agent. The Neutron L3 agent provides router namespaces and
SNAT for the lab's routed tenant/external network topology. Disable OVN
services and do not use OVN routing. Keep the external network and its uplink
inside the Lima guest, with outbound connectivity through the guest's NAT
connection. Verify router namespaces, DHCP, metadata access, and outbound
routing; in VM mode verify these from a booted workload as well. Resolve exact
DevStack service aliases against the selected stable release during implementation.
Enable Swift if required by the selected deployment interface.
Keep provisioning DHCP and bridges inside the outer VM;
do not bridge a provisioning network onto the Mac's physical LAN.

Run operator commands inside Lima; provide SSH forwarding instructions for APIs
and workload access. Store code, databases, logs, and nested disks on guest
Linux storage. Persist generated credentials and state outside Git. Bind any
host API forwards to loopback only.

Builder choice: select one available stable OpenStack release compatible with
Ubuntu 24.04, use matching branches for every project, and record resolved
commits and image checksums after successful deployment. Do not silently upgrade
existing stacks. Exact scripts and dependency versions are implementation calls.

## Hardware backends

Size all OpenStack services for one operator and a few test nodes. Use one
instance of each required service, no HA replicas, `API_WORKERS=1`, and explicit
single-worker settings for API/conductor/agent services where supported by the
selected release. Check generated service configs and actual processes because
the common worker setting may not cover every service. Tune Horizon's web
worker pool and database connection pools for this low-concurrency use case.
Keep Cinder, Glance, Horizon, and the Neutron L3 agent enabled. Disable unrelated
optional services and automatic Tempest runs; retain diagnostic logs.

Initially budget 4 outer vCPUs and 8 GiB RAM for the shared control plane.
Treat this as a validation target, not a demonstrated minimum. Measure peak
installation/deployment memory and steady-state memory with all required
services running. Test a 6 GiB control-plane budget only after the 8 GiB
configuration passes; retain the smallest tested budget that passes service
and scheduling acceptance without OOM kills or sustained swap pressure.
Provision backing nodes serially to limit transient CPU and memory pressure.
Size the VM backend's outer memory as the validated control-plane budget plus
the configured RAM of both backing VMs, including provisioning-time RAM.
Do not count sparse disk capacity or swap as a substitute for available RAM.
Expose outer CPU/RAM overrides and report measured requirements. If the initial
budget fails, increase it explicitly and document the reason.

Fake: 4 CPUs, 8 GiB RAM, 80 GiB disk initially. Ironic fake-hardware with fake
boot, deployment, power, and management interfaces; disable automatic cleaning
and use an appropriate nonphysical network interface. Enroll nodes directly,
without allocating libvirt domains or requesting nested virtualization. Fake
ACTIVE state represents a simulated deployment; no OS boots.

VM: 4 CPUs, 16 GiB RAM, 100 GiB disk initially, reduced after sizing validation.
Use libvirt/QEMU ARM64 backing
VMs, UEFI firmware, a sushy-tools Redfish BMC emulator, real network boot, IPA
deployment, and a minimal ARM64 CirrOS guest image with SSH and console login.
Start with two backing nodes, each with 1 vCPU and a 5 GiB sparse root disk.
Use 4 GiB RAM per node as the initial deployment baseline, then test 3 GiB,
2 GiB, 1 GiB, and 512 MiB configurations in descending order until one fails.
Use the smallest configuration that passes the complete deployment, final OS
boot, SSH/console login, and delete/redeploy cycle, repeating that cycle once
at the chosen size. Bound each attempt and keep logs. Stop reducing memory at
the first failure; do not treat OS-only boot success as a deployment success.
Record the tested minimum with the exact IPA and guest image versions; expose
RAM as an override. If only 4 GiB passes, retain it and explain that the IPA
deployment ramdisk sets the limit. Never claim 512 MiB deployment support before
testing it. Use sparse storage and no extra data disks by default. If CirrOS
cannot pass ARM64 UEFI deployment and login on the chosen release, use a minimal
ARM64 cloud image and record the reason and resulting resource needs.
A successful deployment
must demonstrate IPA callback, image writing, final OS boot, and SSH access
from within the outer VM. Nova ACTIVE alone is insufficient evidence.

Use nested KVM when available. M3 and later with macOS 15 or later may enable
Lima nestedVirtualization, but preflight must verify usable /dev/kvm and libvirt
capabilities inside the guest. M1/M2 run the outer Lima guest normally but
cannot use this nested acceleration. Provide explicit `--accelerator tcg`
software emulation for backing VMs, label it slow, and apply bounded longer
deployment timeouts. Never silently fall back from KVM to TCG. Backend vm with
automatic acceleration fails with an actionable explanation if KVM is absent.

## Scheduling data and experiments

Every node has resource_class `baremetal`, yielding one indivisible
CUSTOM_BAREMETAL unit. CPU, RAM, and disk requests are disabled for scheduling
through resources:VCPU=0, resources:MEMORY_MB=0, resources:DISK_GB=0. Retain valid
flavor disk sizing for deployment. GPU traits are CUSTOM_GPU_A100,
CUSTOM_GPU_H100, CUSTOM_GPU_COUNT_4, and CUSTOM_GPU_COUNT_8; count traits denote
exact profiles, not arithmetic or minimum-count matching.

Fake mode has two CPU-only, two A100/count-4, and two H100/count-8 nodes. VM mode
has one A100/count-4 and one H100/count-8 node; scaling is configurable and
subject to memory checks. Common flavors request a whole node, A100/count-4,
or H100/count-8. Use identical flavor definitions in both modes. Add one
intentionally impossible flavor for a negative scheduling test.

Show resource-provider inventories and traits, Placement allocation candidates,
Nova's selected Ironic node UUID, instance-to-node association, and allocations.
Explain that Placement supplies candidates and Nova makes the final selection;
matching nodes need not be selected in a deterministic order. Raw candidate
queries may differ from Nova's complete request; label them accordingly.

Acceptance: required traits exclude mismatches; each successful request
allocates exactly one complete node; exhausting eligible nodes or requesting
an impossible profile produces ERROR with NoValidHost; deleting test servers
eventually releases allocations and returns nodes to available. Poll with
deadlines to accommodate asynchronous state. Validation cleans up only servers
it created, including failed builds, and can be rerun safely. In VM mode also
prove the real boot workflow above. Reseeding must not mutate active nodes or
duplicate existing resources. Preserve logs and partial state on failures.
The login acceptance test checks a shell plus basic filesystem and network
inspection; no application, accelerator, or performance workload is required.
Keep physical VM sizing independent of simulated GPU count and GPU model.

Service acceptance in both backends also includes a successful Horizon login,
Glance image upload/show/download with checksum verification, and Cinder volume
create/show/delete reaching the expected states. Keep backing storage and
service data across `down`/`up`. Cinder volume attachment and Ironic boot from
volume are separate integration capabilities; document their actual support
in the selected release and do not claim validation from volume creation alone.

## Sources and remaining implementation checks

- https://docs.openstack.org/ironic/latest/contributor/devstack-guide.html
- https://docs.openstack.org/ironic/latest/contributor/arm-devstack-guide.html
- https://docs.openstack.org/ironic/latest/admin/drivers/fake.html
- https://docs.openstack.org/ironic/latest/install/configure-nova-flavors.html
- https://docs.openstack.org/nova/latest/admin/scheduling.html
- https://github.com/lima-vm/lima/blob/master/templates/default.yaml
- https://developer.apple.com/documentation/virtualization/vzgenericplatformconfiguration/isnestedvirtualizationsupported
- https://docs.openstack.org/ironic/latest/install/refarch/common.html
- https://download.cirros-cloud.net/0.6.3/
- https://docs.openstack.org/devstack/latest/doc-devstack.pdf

Implementation must validate the selected release's ARM64 network boot images,
UEFI bootloader paths, fake-driver Nova deployment prerequisites, and KVM/TCG
domain settings. These are technical checks for the builder, not user decisions.
Initial sizes are proposed defaults, not measured capacity guarantees.


## Amendment: smaller fresh-install storage profile (2026-11-10)

The user's request to use less disk space authorizes a smaller storage profile.
This amendment supersedes the earlier 80 GiB fake / 100 GiB VM outer-disk
budgets and 20 GiB Cinder budget for fresh installations only. Both backends
now start with a 40 GiB sparse outer disk and a 5 GiB Cinder backing pool.
Each virtual physical server retains its sparse 5 GiB disk. RAM defaults and
the required deployment, login and repeatability checks remain as specified.

Preflight requires 20 GiB of free host space for creating a fresh lab and
5 GiB for resuming an existing lab. These are operational guard thresholds,
not measured minimum installation requirements. The existing fake lab's actual
host disk use is approximately 8.9 GiB. An additional VM-backend installation
is estimated to use 11–15 GiB; real VM disk use remains unmeasured. The host
had 23.4 GiB free when this profile was selected. Sparse files can grow toward
their configured capacities.

Preserve existing disks and volume pools: the installed fake lab keeps its
80 GiB outer disk and 20 GiB Cinder pool. Do not shrink filesystems, delete
resources, or recreate a lab merely to adopt the new fresh-install defaults.
The smaller storage profile requires its own fresh-install and VM acceptance;
the successful existing fake installation alone does not validate those
capacities. The later validation result is recorded in the clarification below.


## Clarification: fake installation versus runtime RAM (2026-11-11)

Fresh fake-backend installations retain the tested 8 GiB outer-RAM default.
The existing installation passed service, full scheduling, retained-resource
persistence and corrected restart checks after reducing runtime RAM to 6 GiB.
A fresh installation at 6 GiB has not been tested, so that runtime result does
not change the installation default. Saved settings, including the existing
fake VM's 6 GiB budget, remain unchanged. Neither budget is a measured minimum.
VM-mode outer RAM and backing-node sizing criteria remain unchanged.

The fresh 40 GiB / 5 GiB VM installation and four unassisted real deployments
at 4096 MiB per backing node have now passed. The installed Lima disk occupies
approximately 11 GiB on the host. Smaller backing-node RAM and storage-growth
limits still require measurement; the original storage estimates above record
the decision context rather than these later observations.


## Measured completion (2026-12-06 UTC)

The retained VM runtime passed four serial deployments at 12 GiB outer RAM
and 3072 MiB per backing node, with SSH, metadata, outbound networking,
IPA/image-write evidence and cleanup. Both GPU exhaustion requests and the
impossible trait request passed. Restart/persistence and final resume passed;
all required Neutron agents were healthy and no systemd units were failed.
The memory sampler observed no OOM kills or swap counter growth. A healthy
2048 MiB backing-node trial failed during IPA initramfs unpacking; 3072 MiB
is retained for the locked artifact, without claiming a universal minimum.

A 256 MiB Glance checksum roundtrip and an unattached 1 GiB Cinder volume
lifecycle passed and cleaned up. The host Lima disk occupied approximately
14 GiB after these checks. This bounded check does not establish maximum
storage capacity or Cinder attachment/block-I/O behavior. Fresh-install RAM
defaults remain 8 GiB fake and 16 GiB VM with 4096 MiB backing nodes. Lower
fresh-install budgets, M1/M2 TCG and concurrent deployments remain untested.
See [validation](../../validation.md) for the evidence and exact scope.


## AMD MI350P scheduling extension (2026-12-06)

The additional requested model uses `CUSTOM_GPU_AMD_MI350P` and
`lab-mi350p`, requesting one whole `CUSTOM_BAREMETAL` unit without assuming
an unprovided GPU count. Fake mode appends two nodes to preserve its first
six profiles. VM layouts cycle A100/H100/MI350P, leaving the default two-node
layout unchanged and including AMD when at least three nodes are configured.
No additional VM is started by this extension. Existing active-node and
operator-maintenance protections apply when reseeding. Trait vocabulary is
registered in Placement even for profiles absent from the configured nodes.
This extends metadata scheduling only; no GPU device or driver is emulated.

## Retained three-node VM expansion (2026-12-08)

The user requested a real backing VM for MI350P. The retained lab now has three
one-vCPU, 3072 MiB backing VMs with independent sparse 5 GiB disks, inside a
15 GiB Lima guest. `lima-vm-3` maps to libvirt `node-2` and carries
`CUSTOM_GPU_AMD_MI350P`. The A100/H100 UUIDs and disks remain intact. A targeted
journaled enrollment helper supports interrupted execution without recreating
existing resources. The new node UUID sorts after both original UUIDs so
normal seeding preserves their profile assignments. Saved host and guest
counts and DevStack's `IRONIC_VM_COUNT` are all three. `up` continues to reject
implicit changes to existing hardware settings. See validation for live-test
results and the distinction between scheduling metadata and GPU hardware.
