# Ironic / Placement lab on Lima

Explore how OpenStack selects a whole bare-metal server when a flavor requests
GPU traits. Run DevStack in an Ubuntu ARM64 Lima VM, with either simulated
Ironic nodes or small virtual machines that stand in for physical servers.
GPU models and counts are labels for scheduling experiments; neither backend
provides an AMD or NVIDIA GPU device.

The lab also lets you investigate Ironic Python Agent (IPA), Redfish, and the
difference between discovered hardware inventory and the properties and traits
used for scheduling. Start with the
[beginner exploration guide](docs/exploration-guide.md) for explanations,
commands, and a one-server-at-a-time walkthrough.

Included services are Keystone (authentication), Nova (servers), Placement
(resource tracking), Ironic (bare-metal provisioning), Glance (images), Cinder
(volumes), Horizon (dashboard), and Neutron ML2/Open vSwitch networking with
**L3, DHCP, and metadata agents**. The L3 agent provides routing and SNAT.
Provisioning networks stay inside the Lima guest.

## Start

On an Apple Silicon Mac, install [Lima](https://lima-vm.io/docs/installation/)
and Python 3, then run these commands from this project directory:

```sh
brew install lima
./lab up --backend fake
./lab status --backend fake
./lab credentials --backend fake
./lab candidates --backend fake a100
```

The first installation downloads Ubuntu, packages, and OpenStack source. Repeat
`up` to resume an interrupted installation or start a stopped lab. It restores
transient network configuration and existing services. Every example specifies
a backend because fake and VM labs have separate data and credentials.

Horizon is at [localhost:8080/dashboard](http://127.0.0.1:8080/dashboard) for fake
mode and [localhost:8081/dashboard](http://127.0.0.1:8081/dashboard) for VM mode.
Use `./lab credentials --backend vm` for the latter. For API access, use
`./lab openstack --backend vm -- ...`; it executes the CLI inside Lima where
the service endpoints are reachable. Host port forwards bind to loopback.

## Choose a backend

| | `fake` | `vm` |
| --- | --- | --- |
| Ironic hardware | Eight `fake-hardware` nodes | Two ARM64 libvirt/QEMU nodes by default; configurable |
| Power and deployment | Simulated API operations | Emulated Redfish BMC controls actual backing VMs |
| PXE and IPA | No packets or ramdisk run | UEFI/PXE boots IPA; IPA writes the Glance image to the backing disk |
| Final server | API record; no OS, console, or SSH | Login-capable guest OS on the selected backing VM |
| Useful for | Traits, flavors, candidates, allocations, exhaustion | The same scheduling plus provisioning, IPA, Redfish, and guest inspection |
| Fresh outer-VM default | 4 CPUs, 8 GiB RAM, 40 GiB sparse disk | 4 CPUs, 16 GiB RAM, 40 GiB sparse disk |

Defaults are installation budgets, not measured minimums. Fresh backing VMs
have 1 vCPU, 4 GiB RAM, and a sparse 5 GiB disk each. IPA needs more RAM than the
final login-only guest. Fresh Cinder storage has a separate 5 GiB budget within
the outer disk. Sparse disk capacity is a growth limit, not immediate host use.
Existing installations preserve their saved sizes.

M1/M2 Macs support Lima and fake mode. Backing VMs require explicitly selected,
slow software emulation there:

```sh
./lab up --backend vm --accelerator tcg
```

For nested KVM on a supported M3-or-later Mac with macOS 15 or later:

```sh
./lab down --backend fake
./lab up --backend vm
```

There is no automatic KVM-to-TCG fallback. Initial overrides include `--cpus`,
`--memory` (outer RAM in GiB), `--node-memory` (per-node RAM in MiB),
`--node-count` (at least two), and `--deploy-timeout`. A fresh three-profile lab
at the default backing-node size can use:

```sh
./lab up --backend vm --node-count 3 --memory 18
```

`up` preserves saved settings and refuses to resize or change an existing
instance's node count. It never stops an unrelated VM. Preflight normally
reserves **2 GiB for macOS** and budgets 6 GiB plus all backing-node RAM for the
VM backend. The explicit `--allow-memory-overcommit` option permits a start
below those memory budgets and prints warnings. It is required on each such
start, does not resize anything, and does not bypass disk, ownership, or
accelerator checks. Allowing swap does not guarantee acceptable performance.
Fresh installation needs at least 20 GiB free host disk; resuming needs 5 GiB.

The retained three-GPU lab passed one complete serial deployment/login/delete
cycle per GPU profile at **12 GiB outer RAM**, with three **2 GiB backing VMs**,
while `latch-arm64` remained running at 8 GiB. To start
that existing configuration (no memory override needed):

```sh
./lab up --backend vm
```

Use serial deployment at this reduced budget: delete a test server and wait
for its node to become available and power off before creating the next one.
The launcher does not enforce this. `boot-check --cycles 1` does serial boots;
`verify` holds multiple servers concurrently. Measured results, previous sizing
trials, and limits are recorded in [validation.md](docs/validation.md), rather
than implied by the defaults above.

A later 10 GiB outer-VM trial passed startup and Horizon, Glance, and Cinder
checks, then was stopped before completing its first GPU boot. It is **not
validated for deployment**. The retained local instance is currently at that
trial size and needs `./lab up --backend vm --allow-memory-overcommit` when
starting from stopped. The completed three-profile result above is at 12 GiB.

OpenStack sources use matching `stable/2026.2` branches. VM mode uses a separately
recorded `ipa-debian-arm64-master` artifact because the stable ARM64 artifact
was unavailable. Its first download locks checksums and manifests. Starting an
existing installation does not upgrade sources or replace that ramdisk.
Exact provenance is under `/opt/stack/lab-state/` inside Lima.

The retained 2 GiB profile uses a 3600-second deployment timeout and
`rootfstype=ramfs` for the temporary IPA boot filesystem. This avoids the
initial tmpfs size limit during unpacking; it does not shrink IPA. All three
profiles passed with this locked artifact. Fresh-install defaults remain
conservative because a newly downloaded IPA artifact can have different
requirements. See the [IPA boot explanation](docs/exploration-guide.md)
and [measured results](docs/validation.md).

The small service profile keeps Nova, Placement, Ironic, Keystone, Neutron,
Glance, Cinder, and Horizon. API workers and database connection pools are
small. On installation or an idle resume, `tune-services.py` also reduces
MariaDB connection/cache budgets, disables its Performance Schema diagnostics,
uses one Redfish emulator worker, and limits glibc allocator arenas. Neutron
keeps one RPC worker handling agent reports, plus the L3, DHCP, metadata, and
Open vSwitch agents. The profile sets no hard process memory caps. Original
configuration backups are private under
`/opt/stack/lab-state/service-tuning-originals/`; applying changed settings
restarts services and is deferred while Nova servers or backing VMs exist.

## Scheduling experiments

All nodes expose one whole-node resource, `CUSTOM_BAREMETAL`. GPU traits narrow
which nodes qualify; they do not create GPU devices or divide a node into GPU
slots. The seeded profiles are:

| Flavor | Required traits | Fake nodes | VM layout |
| --- | --- | --- | --- |
| `lab-cpu` | None | Any node | Any node, including GPU-labelled nodes |
| `lab-a100` | `CUSTOM_GPU_A100`, `CUSTOM_GPU_COUNT_4` | Two | First profile |
| `lab-h100` | `CUSTOM_GPU_H100`, `CUSTOM_GPU_COUNT_8` | Two | Second profile |
| `lab-mi350p` | `CUSTOM_GPU_AMD_MI350P` | Two | Third profile, if configured |
| `lab-impossible` | `CUSTOM_GPU_A100`, `CUSTOM_GPU_COUNT_8` | None | None |

MI350P has a model trait only; no GPU count is assumed. Count traits describe
exact labels, not a numeric minimum. Profiles cycle A100/H100/MI350P when more
VM nodes are configured; do not infer the profile from a libvirt domain name.
A default two-node VM lab has no MI350P candidate. The retained lab has all
three profiles.

```sh
./lab candidates --backend vm a100
./lab candidates --backend vm h100
./lab candidates --backend vm mi350p
./lab candidates --backend vm impossible
```

These read-only queries show Placement candidates, inventories, and traits.
Nova makes the final scheduling decision. Follow the
[exploration guide](docs/exploration-guide.md) to create your own flavors, boot
one server for each model, map the server UUID to its selected Ironic node, and
compare Redfish and IPA data. Use an **image UUID**, since names need not be
unique.

## Check the lab

| Command | What it does |
| --- | --- |
| `./lab doctor --backend vm` | Read-only host/configuration diagnostics |
| `./lab logs --backend vm` | Display service logs |
| `./lab verify --backend fake` | Create simulated servers, check traits/allocations/exhaustion and impossible requests, clean up |
| `./lab verify --backend vm` | Equivalent scheduling exercise with real deployments held concurrently; needs sufficient RAM |
| `./lab boot-check --backend vm -- --cycles 1` | One serial deploy/login/delete cycle for every configured GPU profile |
| `./lab boot-check --backend vm -- --profile mi350p --cycles 1` | One cycle for the AMD profile only |
| `./lab services --backend fake` | Glance checksum roundtrip, Cinder volume lifecycle, Horizon login, Neutron agent/network checks |
| `./lab services --backend vm` | Those service checks plus default boot acceptance: two serial cycles per configured GPU profile |

Run resource-creating checks on otherwise idle nodes. Default `boot-check`
without `--cycles 1` runs two cycles per profile: four boots in the default
two-node layout, six with three profiles. It uses an ephemeral SSH keypair and
checks IPA callback/image-write evidence, SSH, filesystem access, metadata UUID,
and outbound HTTP/DNS. It deletes its own servers and keys and waits for node
and allocation release. Evidence is under
`/opt/stack/lab-state/acceptance/` in the guest. Nova `ACTIVE` alone establishes
neither successful guest login nor a safe RAM minimum. A Cinder volume lifecycle
does not establish volume attachment or Ironic boot-from-volume support.

## Shell and retained state

```sh
./lab shell --backend vm
# These commands run inside the outer VM as stack:
. /opt/ironic-lab/cloud.sh
openstack server list
sudo virsh list --all
```

Use the [guide's login and console steps](docs/exploration-guide.md#log-in-and-watch-provisioning)
to inspect a deployed guest. Fake nodes have neither endpoint.

```sh
./lab down --backend vm
./lab up --backend vm
```

`down` stops Lima and keeps disks, OpenStack data, and credentials. Ignored host
`.state/` files store settings and ownership; Linux storage inside Lima holds
service data, sources, images, and backing disks. Preserve both. Reseeding
leaves matching nodes unchanged, refuses to reprofile active nodes, and skips
operator-maintained nodes.

The workspace verifies instance identity before mutation. For interrupted
creation with an intact creation token, use `./lab recover-create --backend vm`
then retry `up`. For a legacy installation without an ownership record, inspect
`./lab doctor --backend vm`, then use the reviewed fingerprint with
`./lab migrate-state --backend vm --instance-id <vz_id_sha256>`. Migration
preserves disks and services.

Advanced helpers include `/opt/ironic-lab/persistence-check.py` for retained
resources across restart, `resize-node-memory.py` for idle backing-node RAM
trials, `add-mi350p.py` for an explicitly planned idle-lab expansion, and
`prepare-http-ipa.py` for the optional boot-transfer experiment. These do not
replace Lima sizing or ownership checks. See the
[validation record](docs/validation.md) and
[approved design](docs/superpowers/specs/2026-11-10-ironic-lima-design.md) for their
recorded use, acceptance criteria, and limitations.
