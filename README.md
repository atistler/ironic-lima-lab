# Ironic / Placement lab on Lima

Run OpenStack DevStack in an Ubuntu ARM64 Lima VM to explore how Nova flavors
and required traits select Ironic nodes. GPU models and counts are scheduling
metadata; this lab does not provide GPU devices.

The lab includes Keystone, Nova, Placement, Ironic, Glance, Cinder, Horizon,
and Neutron ML2/Open vSwitch with the L3, DHCP, and metadata agents. The L3 agent
provides routing and SNAT. Provisioning networks stay inside the Lima guest.

## Start

Install [Lima](https://lima-vm.io/docs/installation/) on an Apple Silicon Mac.
Python 3 is also required on the Mac.

```sh
brew install lima
./lab up --backend fake
./lab status --backend fake
./lab credentials --backend fake
```

The first installation downloads Ubuntu, packages, and OpenStack source and
can take considerable time. Run the same `up` command again to resume an
interrupted installation. After installation, `up` starts existing services
and restores transient bridge addresses, routes, and NAT. Host
settings live in ignored `.state/`; service data, source, credentials, and
backing disks live on Linux storage inside Lima. Keep both if you want to
preserve the lab. Source/image version records belong to the installation;
starting an existing lab does not request an upgrade. Resolved source commits,
Python packages, and image checksums are recorded under
`/opt/stack/lab-state/` inside the guest.

Open Horizon at [http://127.0.0.1:8080/dashboard](http://127.0.0.1:8080/dashboard)
for fake mode, or
[http://127.0.0.1:8081/dashboard](http://127.0.0.1:8081/dashboard) for VM mode.
Retrieve the generated credentials with the command above. Host forwards bind
to loopback. Run API commands through `./lab openstack` so service endpoints
remain reachable from inside Lima.

## Choose a hardware backend

| Backend | Ironic nodes | What happens during deployment | Initial outer VM budget |
| --- | --- | --- | --- |
| `fake` | Eight fake-hardware nodes | Ironic simulates operations; no PXE packet, guest OS, or SSH target exists | 4 CPUs, 8 GiB RAM, 40 GiB sparse disk |
| `vm` | Two ARM64 QEMU/libvirt VMs by default, with emulated Redfish BMCs | Ironic powers on the VM, network-boots IPA, writes its disk image, then boots the guest OS | 4 CPUs, 16 GiB RAM, 40 GiB sparse disk |

These are fresh-install defaults, **not measured minimum requirements**.
Fresh fake installs use 8 GiB, the tested installation budget. An existing
fake installation also passed runtime checks at 6 GiB; its saved settings
are preserved. A fresh install at 6 GiB has not been tested.
Each backing VM initially has 1 vCPU, 4 GiB RAM, and one sparse 5 GiB disk.
The deployment ramdisk can require much more RAM than the final login-only OS.
Fresh installs give Cinder a separate 5 GiB storage budget within the outer
disk. Sparse disk capacity is a growth limit, not immediate host allocation.
The existing fake lab retains its original 80 GiB disk and 20 GiB Cinder pool;
these changes do not shrink or recreate existing storage. A fresh VM-backend
installation with the reduced profile has succeeded. Glance checksum
upload/download, a 1 GiB Cinder volume create/delete, and a real Horizon admin
login have also passed there. The four-boot VM baseline has passed at
4 GiB per backing node, and a repeated four-boot trial also passed at 3 GiB.
The healthy 2 GiB retry failed on both nodes while unpacking the IPA initramfs,
followed by a root-filesystem kernel panic. The retained backing-node budget
is 3 GiB for this locked IPA image and boot configuration. Trials at 1 GiB and
512 MiB were skipped under the stop-at-first-failure rule; this is not a
universal Ironic minimum.

Preflight requires at least 20 GiB free host space for a fresh lab and 5 GiB
for resuming an existing one. The existing fake lab occupies approximately
8.9 GiB of actual host disk. The installed VM backend's Lima disk
occupied approximately 14 GiB on December 6 (UTC). Host free space was 91 GiB;
earlier snapshots were 16 GiB after installation and 23.4 GiB at the storage-profile
change. Sparse images, logs, Cinder volumes and
backing disks can grow, so these observations do not establish a disk minimum.

The fake control plane has passed service and scheduling checks at 6 GiB;
this is a tested budget, not a measured RAM minimum. The retained backing-VM
budget is 3 GiB with the current image and boot configuration. The sizing
sequence is 8 GiB then 6 GiB for fake mode, and
4096, 3072, 2048, 1024, then 512 MiB per backing VM, stopping at the first failed
full deployment.
The retained size must pass boot/login and delete/redeploy twice without OOM
kills or sustained swapping. At 8 GiB, fake installation, service acceptance
and full trait/allocation/exhaustion scheduling checks have passed. Service,
scheduling and retained-resource persistence checks also passed at 6 GiB after
manual recovery from a Neutron startup-order race. A second reboot with the
dependency fix then passed service acceptance without manual restarts. A
retained fake server was observed as `SHUTOFF` after restart: `FakeDeploy.deploy`
is a no-op that never powers on the node, and Nova reconciles the server to
the recorded power state. An explicit `server start` restored `ACTIVE` with
its node association and allocation unchanged. This is simulated deployment
behavior; the resources persisted. The unassisted VM baseline passed all four
boots at 4 GiB per backing node: two A100 and two H100 cycles, each including
IPA/image-write evidence, SSH, metadata, outbound access and cleanup. Smaller
backing-node RAM trials passed at 3 GiB and failed at 2 GiB during IPA
initramfs unpacking. At a 12 GiB outer-VM runtime budget, restart, retained
resource/guest-disk persistence and service checks passed. All four final
serial boots also passed at that outer budget, with no OOM kills or swap
activity in the recorded two-hour window. A bounded 256 MiB Glance checksum
roundtrip and Cinder 1 GiB volume lifecycle passed with owned-resource cleanup.
The retained lab now uses a 15 GiB outer VM and three 3 GiB backing VMs for
A100, H100 and MI350P. Three-profile scheduling and exhaustion checks passed,
as did a complete MI350P deployment, SSH, metadata, outbound HTTP and cleanup
cycle.
See
[the validation record](docs/validation.md) for observations and limits.

OpenStack services use matching `stable/2026.2` source branches. The upstream
ARM64 IPA artifact for that stable release is unavailable, so VM mode currently
uses the published `ipa-debian-arm64-master` ramdisk. The first download locks
its SHA256 checksums and saves its build manifests; later starts reuse that
artifact. The recorded IPA build has passed the four-boot baseline with the
stable Ironic conductor; a different artifact needs fresh acceptance. The source branch alone does not
pin the IPA version. Check `/opt/stack/lab-state/ipa/` for the exact recorded
artifact provenance.

Fresh VM installations transfer IPA through TFTP. An optional HTTP transfer
path passed one full A100 deployment at 4 GiB, but took approximately 12
minutes versus approximately 7 minutes with TFTP. It was slower in this trial
and has been rolled back to TFTP in the validation lab. It keeps GRUB PXE boot
and the same locked IPA artifact.
To prepare and explicitly enable it inside an idle VM lab:

```sh
sudo python3 /opt/ironic-lab/prepare-http-ipa.py prepare
sudo python3 /opt/ironic-lab/prepare-http-ipa.py enable
sudo systemctl restart devstack@ir-cond.service
```

To restore the saved configuration, run the helper with `rollback` and restart
the same service. Rollback refuses to overwrite intervening configuration edits.
The repeated 3072 MiB TFTP trial passed all four boots, two per profile,
with a bounded Placement readiness check before each positive request. An
earlier immediate redeployment failed before boot while Placement had no
candidates; that scheduling failure did not establish a RAM failure.
The subsequent healthy 2 GiB trial failed during IPA initramfs unpacking;
3 GiB is retained for the recorded configuration.

Use nested KVM on supported M3-or-later Macs with macOS 15 or later:

```sh
./lab down --backend fake
./lab up --backend vm
```

M1/M2 Macs can run Lima and fake mode. For backing VMs, explicitly select
software emulation; this is slow:

```sh
./lab up --backend vm --accelerator tcg
```

There is no automatic KVM-to-TCG fallback. Fake and VM modes use separate Lima
instances, `ironic-fake` and `ironic-vm`. The preflight reserves memory for macOS,
reports competing VMs, and never stops another VM. On a 24 GiB Mac, run one lab
backend at a time and explicitly stop any other VM when necessary.

Initial sizing overrides are available through `--cpus`, `--memory` (outer RAM
in GiB), `--node-memory` (each backing VM's RAM in MiB), and
`--node-count` (at least two, cycling A100/H100/MI350P profiles). Increasing the
node count also requires enough outer RAM: 6 GiB plus all backing-node RAM.
`--deploy-timeout` sets the client wait and Ironic deployment-callback deadline; defaults
are 2400 seconds with KVM and 7200 seconds with explicit TCG. The CLI preserves
saved settings and rejects changing an existing VM through `up`; changing
hardware safely is a separate operation. Lower RAM settings need full
deployment and login validation before being treated as supported.

The workspace records each Lima instance's identity and refuses to mutate a
replacement VM with the same name. New instances use the directory identity;
legacy migrations retain the VZ machine fingerprint. If creation was interrupted
after Lima created the instance but before ownership was saved, run
`./lab recover-create --backend vm`, then retry `up`. Recovery requires the
original random creation token in both workspace state and Lima configuration.
A legacy installation without an ownership record
requires a one-time reviewed migration. Inspect `./lab doctor --backend vm`,
then run `./lab migrate-state --backend vm --instance-id <vz_id_sha256>` using
the fingerprint of the existing lab you inspected. Use `--backend fake` for
its separate record. Migration preserves disks and services.

## Explore flavors and traits

All nodes advertise one indivisible `CUSTOM_BAREMETAL` resource. Flavors request
one whole node and set the standard VCPU, MEMORY_MB, and DISK_GB resource requests
to zero. Their small RAM/vCPU/disk fields do not emulate GPU hardware.

| Flavor | Required traits | Fake nodes | Default VM nodes |
| --- | --- | --- | --- |
| `lab-cpu` | None | Any of eight | Any of two |
| `lab-a100` | `CUSTOM_GPU_A100`, `CUSTOM_GPU_COUNT_4` | Two | One |
| `lab-h100` | `CUSTOM_GPU_H100`, `CUSTOM_GPU_COUNT_8` | Two | One |
| `lab-mi350p` | `CUSTOM_GPU_AMD_MI350P` | Two | None; third VM node when configured |
| `lab-impossible` | `CUSTOM_GPU_A100`, `CUSTOM_GPU_COUNT_8` | None | None |

MI350P is a model-only profile: no GPU count is assumed. Its flavor requests
`resources:CUSTOM_BAREMETAL=1`, zero standard VCPU/MEMORY_MB/DISK_GB
resources, and `trait:CUSTOM_GPU_AMD_MI350P=required`. All profiles describe
scheduling metadata; the ARM64 guest provides no AMD or NVIDIA device/driver.

Fake mode appends MI350P nodes as `lima-fake-7` and `lima-fake-8`, preserving
the original six node profiles. Run `./lab seed --backend fake` after starting
that backend to add them. A two-VM installation keeps A100/H100;
its MI350P candidate list is empty. A **fresh** three-node VM installation can
use `./lab up --backend vm --node-count 3 --memory 18` with the default 4 GiB
backing nodes, subject to host RAM preflight. `up` never changes an existing
node count. The retained lab was expanded explicitly to three 3072 MiB backing
nodes and a 15 GiB outer VM, preserving the A100/H100 identities and disks.
Its third node is `lima-vm-3` / libvirt `node-2`, with the MI350P trait.
VM profiles cycle A100/H100/MI350P in sorted UUID order; upgrading an older
layout with more than two nodes can reprofile idle nodes during seed, and
refuses mismatching active nodes. Scheduling verification tests every GPU
profile configured in that backend. Boot acceptance defaults to those same
profiles; select AMD alone with `--profile mi350p` when an AMD node exists.

```sh
./lab candidates --backend fake mi350p
./lab openstack --backend fake -- server create amd-test \
  --flavor lab-mi350p --image IMAGE_ID --network private
./lab boot-check --backend vm -- --profile mi350p --cycles 1
```

For the retained three-node VM lab, inspect candidates for each model:

```sh
./lab candidates --backend vm a100
./lab candidates --backend vm h100
./lab candidates --backend vm mi350p
./lab verify --backend vm
```

`verify` boots one server per GPU profile, checks the selected Ironic node's
traits and whole-node Placement allocation, and holds earlier servers while
checking later profiles. It also checks that a second request for each occupied
profile fails with `NoValidHost`, then deletes its test servers. To exercise
deployment and SSH login serially for all three profiles, use
`./lab boot-check --backend vm -- --cycles 1`.

The targeted guest helper `guest/add-mi350p.py` records its resource identities
in `/opt/stack/lab-state/mi350p-expansion.json` before enrollment. It is for
expanding an idle two-node lab after an explicit outer-memory resize; it does
not resize Lima or change host settings. Interrupted enrollment can be retried
with the same journal. It refuses conflicting resources and never deletes
existing nodes or disks. The host's saved `node_count`, guest runtime count and
DevStack `IRONIC_VM_COUNT` must all be three before normal reseeding/resuming.

`lab-cpu` is a generic whole-node flavor: it can also select a GPU-labelled node.
Count traits describe exact profiles; they do not mean “at least this many” or
consume individual GPUs. Matching nodes may be selected in any order.

```sh
./lab openstack -- flavor list
./lab openstack -- flavor show lab-a100
./lab candidates --backend fake a100
./lab candidates --backend fake h100
./lab candidates --backend fake impossible
```

The candidate command prints Placement allocation candidates, provider
inventories, and traits. These are raw Placement queries. Nova supplies the
complete server request and makes the final selection.

Create a server with the desired flavor, using the bootable ARM64 image shown
by `image list`:

```sh
./lab openstack -- image list
./lab openstack -- server create gpu-test --flavor lab-a100 --image IMAGE_ID --network private
./lab openstack -- server show gpu-test
./lab openstack -- --os-cloud devstack-system-admin baremetal node list --long
```

Replace `IMAGE_ID` with the image UUID. Use `server show` to obtain the server
UUID, then inspect its Placement allocation and its Ironic node:

```sh
./lab openstack -- resource provider allocation show SERVER_UUID
./lab openstack -- --os-cloud devstack-system-admin baremetal node show NODE_UUID
./lab openstack -- --os-cloud devstack-system-admin baremetal node trait list NODE_UUID
./lab openstack -- server delete --wait gpu-test
```

The selected node's `instance_uuid` associates it with the Nova server. Its
provider allocation should contain exactly one `CUSTOM_BAREMETAL` unit.

## Check the lab

```sh
./lab verify --backend fake
./lab services --backend fake
./lab doctor --backend fake
./lab logs --backend fake
```

`verify` creates uniquely named servers, checks matching traits and whole-node
allocations, exhausts each GPU profile, checks impossible requests fail with
`NoValidHost`, then deletes its own servers and waits for allocations and nodes
to be released. Run it against otherwise idle lab nodes. `services` exercises
a Glance upload/download checksum roundtrip, a Cinder volume lifecycle, a real
Horizon admin login, and Neutron OVS/L3/DHCP/metadata agent and namespace checks.
Volume creation alone does not validate Cinder attachment or Ironic boot from
volume.

Use `--backend vm` for the equivalent VM scheduling checks. A Nova `ACTIVE`
result is sufficient only for the fake scheduling exercise. VM provisioning
acceptance additionally needs IPA callback and image-write evidence, final OS
boot, SSH login, and a successful delete/redeploy cycle. No backing-VM memory
minimum should be inferred from scheduler checks or OS-only boot.

```sh
./lab boot-check --backend vm
# One deployment/login/delete cycle for each of the two profiles:
./lab boot-check --backend vm -- --cycles 1
# Target one profile for diagnostics:
./lab boot-check --backend vm -- --profile a100 --cycles 1
```

By default, `boot-check` runs two deployment/login/delete cycles for each
configured GPU profile: four serial boots for the default A100/H100 layout,
or six for a three-profile layout. It uses an ephemeral SSH
keypair, deploys each selected node, logs in to the final OS, inspects its filesystem and network, verifies that Nova
metadata identifies the same server, checks outbound HTTP/DNS, and requires
node-specific IPA heartbeat and image-write evidence in Ironic's journal.
It cleans up its own server and keypair and waits for node/allocation release.
Missing log evidence is reported as an incomplete check, even if SSH works.
Private evidence is saved under `/opt/stack/lab-state/acceptance/`, with a
separate directory for each profile and cycle. `--profile a100` or
`--profile h100` limits a diagnostic run to that profile.
`./lab services --backend vm` also includes the default four boots after the
service checks; allow additional time and keep both lab nodes idle.

For a backing-node RAM trial, first delete test servers and wait for both
Ironic nodes to be unassociated and their libvirt domains powered off. From
`./lab shell --backend vm`, change both nodes' persistent memory together:

```sh
sudo python3 /opt/ironic-lab/resize-node-memory.py --backend vm 3072
```

The helper accepts 4096, 3072, 2048, 1024 or 512 MiB, refuses busy nodes or
running domains, and updates both libvirt XML and Ironic memory properties.
At each size, run the default `boot-check` so both nodes pass two full cycles.
Retain memory/OOM/swap evidence, stop at the first failing size, and restore
the last passing size. Targeting one profile does not complete a sizing trial.

## Shell, login, and persistence

```sh
./lab shell --backend vm
# In the stack user's guest shell:
. /opt/ironic-lab/cloud.sh
openstack server list
sudo virsh list --all
sudo virsh console DOMAIN_NAME
```

For SSH to a deployed VM, find its fixed IP with `server show` and connect from
the outer Lima guest. Use the image's login credentials or an injected Nova
keypair. CirrOS images normally document their login on the console. Inspect
files and networking with `uname -a`, `df -h`, and `ip addr`. Fake nodes have no
console or SSH endpoint.

For a host-side tunnel, obtain Lima's generated SSH configuration:

```sh
limactl list ironic-vm --json | jq -r .sshConfigFile
```

Use that file with `ssh -F SSH_CONFIG -N -L 127.0.0.1:2222:GUEST_FIXED_IP:22 lima-ironic-vm`,
then connect to `127.0.0.1:2222`. Replace the uppercase values with the displayed
configuration path and guest fixed IP; check the `Host` entry in the SSH config
if your Lima version uses another alias. The same technique forwards a chosen
API endpoint through the outer VM.

```sh
./lab down --backend vm
./lab up --backend vm
```

`down` stops the selected Lima VM and retains its disks, OpenStack data, and
credentials. It does not destroy the lab. `up` reseeds idempotently: matching
available or active nodes are left unchanged. `seed` refuses to change an
active node with a mismatching profile or overwrite conflicting flavor
definitions. Operator-maintained nodes are skipped. If a profile update fails,
the lab keeps its own maintenance hold until a successful retry repairs it.

An optional persistence helper records owned resources across an outer reboot.
It has seven local tests and passed live on the VM backend at a 12 GiB
outer-VM budget, retaining the original guest disk marker, node association,
allocation, Glance checksum and Cinder volume across restart. In the
stack shell with `cloud.sh` sourced, run:

```sh
python3 /opt/ironic-lab/persistence-check.py --backend vm prepare
# From the host: ./lab down --backend vm, then ./lab up --backend vm
# Return to the stack shell and source cloud.sh again:
python3 /opt/ironic-lab/persistence-check.py --backend vm check
python3 /opt/ironic-lab/persistence-check.py --backend vm cleanup
```

Use `--backend fake` throughout for fake-mode checks. Keep the same private
record until cleanup succeeds; cleanup removes only resources recorded by the
helper. VM mode checks an original guest-disk marker after reboot. If the
existing server is `SHUTOFF`, `check` starts it and records the transition.

The [approved design](docs/superpowers/specs/2026-11-10-ironic-lima-design.md)
records the resource-sizing and acceptance criteria. Deployment validation and
measured limits must be recorded separately from these starting defaults.
