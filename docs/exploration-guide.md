# Explore GPU scheduling, IPA, and Redfish

This lab answers two related questions: **Why did Nova choose this Ironic
node?** and **What does Ironic know about that node, and where did it learn it?**
The GPU labels are deliberately simulated so you can change scheduling policy
without owning GPU hardware. The VM backend additionally exercises actual
network boot, agent communication, disk-image deployment, and guest login.

## The components and the request

| Component | Role in this lab |
| --- | --- |
| Keystone | Authenticates API clients and controls their access |
| Glance | Stores the final guest OS image |
| Nova | Accepts a server request and schedules/provisions it through Ironic |
| Placement | Tracks resource providers, inventories, traits, and allocations; supplies candidate providers to Nova |
| Ironic | Represents each whole server as a node and manages its provisioning lifecycle |
| Redfish | BMC management API used for out-of-band power/boot operations; emulated here by sushy-tools |
| IPA | Temporary Linux agent booted on the node for in-band deployment and, when requested, inspection |
| Neutron | Supplies networks, ports, DHCP, metadata connectivity, and L3 routing/SNAT |
| Cinder / Horizon | Volume service / web dashboard |

A **Nova server** is the user's instance record. An **Ironic node** is the
machine selected to host it. A **resource provider** is Placement's record of
that machine's schedulable capacity. In this lab, the provider UUID is the
Ironic node UUID; the Nova server has its own, different UUID.

```mermaid
flowchart LR
    F[Flavor: whole node plus required GPU traits] --> N[Nova scheduler]
    N <--> P[Placement candidates and allocations]
    I[Ironic node resource class and traits] --> C[Nova Ironic compute driver]
    C --> P
    N --> D[Ironic deployment]
    D --> R[Redfish: power and boot control]
    D --> A[PXE boots IPA: write image]
    A --> G[Reboot into guest OS]
```

Placement supplies candidates; Nova selects a destination using its complete
request and scheduling checks. Ironic then performs deployment. Placement does
not PXE boot a node or install its OS.

The node's `resource_class=baremetal` becomes `CUSTOM_BAREMETAL` in Placement.
Every node supplies one unit and a server consumes one whole node. GPU traits
are Boolean labels such as `CUSTOM_GPU_A100`; flavors require matching labels.
Ironic node traits are reported to Placement through Nova's Ironic driver.
These are the upstream [bare-metal flavor and trait conventions](https://docs.openstack.org/ironic/2026.2/install/configure-nova-flavors.html).

A `CUSTOM_GPU_COUNT_4` label is an exact profile label, not a numeric resource:
it does not mean “at least four,” and two requests cannot share four GPUs on
one node. `lab-cpu` requests no GPU trait, so a GPU-labelled node is also
eligible. All required traits must match; the deliberately impossible flavor
combines the A100 model with the H100 profile's count label.

## Fake hardware versus backing VMs

| Observation | `--backend fake` | `--backend vm` |
| --- | --- | --- |
| Node and Placement records | Real OpenStack API records | Real OpenStack API records |
| Hardware operations | Fake Ironic interfaces simulate success | Redfish emulator drives libvirt/QEMU domains |
| PXE / IPA | Neither runs | Real network boot and temporary agent OS |
| Image deployment | Simulated | Image written to a backing VM's virtual disk |
| SSH, console, guest disks | No guest exists | Available after deployment |
| GPU data | Seeded traits | Seeded traits; no GPU device is attached to the backing VM |

In VM mode, “physical server” means the libvirt backing VM, not the outer Lima
VM and not the Mac. Redfish talks to its emulated BMC. With the current PXE
configuration, firmware/GRUB loads the IPA kernel and initramfs over the
provisioning network; IPA receives work from Ironic, writes the final image,
and the machine reboots into that OS. Redfish controls power and boot selection;
it is not the PXE file-transfer protocol. The temporary IPA environment and
the final CirrOS guest are different operating systems on the same backing VM.

“Unpacking IPA” happens early in that PXE boot: Linux decompresses the downloaded
initramfs into an initial filesystem in RAM, then starts the agent from it. The
locked artifact in this lab is about 334 MiB compressed and expands to about
903 MiB of archive data. The filesystem, kernel, and running programs need
additional memory. That temporary deployment environment explains why a node
can need substantially more RAM to install CirrOS than to run it afterward.
Increasing a deployment timeout cannot fix an out-of-memory boot failure.

Use fake mode to isolate scheduling behavior. Use VM mode to study the actual
provisioning path. An `ACTIVE` fake server proves simulated scheduling and
allocation, not that an OS ran.

## Start with read-only scheduling queries

Run the following on the Mac, from the project directory. These examples
explicitly target VM mode; substitute `--backend fake` throughout for the fake
lab. Do not mix IDs from separate backends.

```sh
./lab status --backend vm
./lab openstack --backend vm -- flavor list
./lab openstack --backend vm -- flavor show lab-a100
./lab candidates --backend vm a100
./lab candidates --backend vm h100
./lab candidates --backend vm mi350p
./lab candidates --backend vm impossible
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node list --long
```

`candidates` prints raw Placement candidates plus provider inventories and
traits. An empty MI350P result is expected in a default two-node VM lab; the
third profile requires a third configured backing VM. An empty result can also
mean the matching node is already allocated, in maintenance, or not yet
published as available by Nova. Inspect state and allocations before assuming
that the traits are wrong.

For deeper inspection, copy a node UUID from the list and replace `NODE_UUID`
in the commands below:

```sh
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node show NODE_UUID \
  -c uuid -c name -c instance_uuid -c provision_state -c power_state \
  -c maintenance -c resource_class -c properties -f json
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node trait list NODE_UUID
./lab openstack --backend vm -- resource provider inventory list NODE_UUID
./lab openstack --backend vm -- resource provider trait list NODE_UUID
./lab openstack --backend vm -- resource provider usage show NODE_UUID
```

Expect one `CUSTOM_BAREMETAL` inventory unit. The node's GPU traits should also
appear on its provider after Nova synchronizes. The node `properties` may show
CPU architecture, RAM, and boot capabilities; that JSON is not a raw inspection
report. Do not edit Placement directly to change Ironic-owned traits: Ironic
and Nova are their source here.

Ironic commands use the **`devstack-system-admin`** cloud intentionally. The
ordinary `devstack-admin` project cloud used for Nova can lack node visibility
and even return a misleading-looking 404. That is different from a recorded
inspection inventory being absent.

## Create a GPU flavor yourself

The project already supplies `lab-a100`, `lab-h100`, and `lab-mi350p`. To inspect
how they work without changing them, create your own A100 example on the Mac:

```sh
./lab openstack --backend vm -- flavor create learn-a100 --ram 512 --vcpus 1 --disk 5
./lab openstack --backend vm -- flavor set learn-a100 \
  --property resources:CUSTOM_BAREMETAL=1 \
  --property resources:VCPU=0 \
  --property resources:MEMORY_MB=0 \
  --property resources:DISK_GB=0 \
  --property trait:CUSTOM_GPU_A100=required \
  --property trait:CUSTOM_GPU_COUNT_4=required
./lab openstack --backend vm -- flavor show learn-a100
```

The zero resource requests disable standard CPU/RAM/disk accounting for
scheduling and leave the whole-node request. The flavor's display fields do not
resize a backing VM; its disk field can still affect root partition sizing.
The trait requirements filter providers. To make analogous flavors, use a new
flavor name and the following trait properties alongside the same resource
properties:

| Profile | Trait properties |
| --- | --- |
| A100 | `trait:CUSTOM_GPU_A100=required`, `trait:CUSTOM_GPU_COUNT_4=required` |
| H100 | `trait:CUSTOM_GPU_H100=required`, `trait:CUSTOM_GPU_COUNT_8=required` |
| AMD MI350P | `trait:CUSTOM_GPU_AMD_MI350P=required` |

No GPU count is assumed for MI350P. These profiles test scheduling policy;
they do not establish the actual device inventory of any AMD or NVIDIA server.
After your experiment, delete only your example flavor:

```sh
./lab openstack --backend vm -- flavor delete learn-a100
```

## Boot one server and identify its node

These steps create resources. Use idle lab nodes. At the reduced 12 GiB outer
budget, complete **create → inspect → delete → wait for node power-off** for
each profile before starting the next. Do not issue all three creates together.

First list images and copy the **UUID** of the bootable ARM64 CirrOS guest
image. Do not choose IPA kernel/ramdisk images, and do not rely on an image
name being unique.

```sh
./lab openstack --backend vm -- image list --long
./lab openstack --backend vm -- image show IMAGE_UUID
./lab openstack --backend vm -- server create demo-a100 \
  --flavor lab-a100 --image IMAGE_UUID --network private --wait
./lab openstack --backend vm -- server show demo-a100
```

Copy the server's `id` as `SERVER_UUID`, then inspect its allocation and node:

```sh
./lab openstack --backend vm -- resource provider allocation show SERVER_UUID
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node list --long
```

Find the node whose **Instance UUID** equals that server UUID. The provider in
the allocation should be that node's UUID and consume one `CUSTOM_BAREMETAL`.
Now inspect the selected node and compare its traits with the flavor:

```sh
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node show NODE_UUID \
  -c uuid -c name -c instance_uuid -c provision_state -c power_state -c resource_class -f json
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node trait list NODE_UUID
./lab openstack --backend vm -- resource provider trait list NODE_UUID
```

Once finished, delete that server and observe release:

```sh
./lab openstack --backend vm -- server delete --wait demo-a100
./lab openstack --backend vm -- --os-cloud devstack-system-admin baremetal node show NODE_UUID \
  -c instance_uuid -c provision_state -c power_state -f json
./lab openstack --backend vm -- resource provider allocation show SERVER_UUID
./lab candidates --backend vm a100
```

Wait until `instance_uuid` is empty, `provision_state` is `available`,
`power_state` is `power off`, and the server allocation is gone. Allocation
lookup may return an empty result or report that the consumer no longer exists.
Nova's provider update can lag the node state briefly.

Repeat the same create/inspect/delete sequence using this table, keeping the
same chosen image UUID and changing the candidate query to the matching model:

| Server name | Flavor | Expected model trait |
| --- | --- | --- |
| `demo-a100` | `lab-a100` | `CUSTOM_GPU_A100` |
| `demo-h100` | `lab-h100` | `CUSTOM_GPU_H100` |
| `demo-mi350p` | `lab-mi350p` | `CUSTOM_GPU_AMD_MI350P` |

For example, the next create is:

```sh
./lab openstack --backend vm -- server create demo-h100 \
  --flavor lab-h100 --image IMAGE_UUID --network private --wait
# Inspect and delete demo-h100, then wait for release before this create:
./lab openstack --backend vm -- server create demo-mi350p \
  --flavor lab-mi350p --image IMAGE_UUID --network private --wait
```

Each server has a new UUID, even when a previously used node is selected.
Matching nodes can be chosen in any order. With fake mode's two nodes per GPU
profile, the policy guarantees matching traits, not a particular node name.

For an automated serial exercise that also verifies guest login and IPA log
evidence, run `./lab boot-check --backend vm -- --cycles 1`. It creates and
cleans up its own servers and keypairs. Its default without `--cycles 1` is two
cycles per configured GPU profile. In contrast, `verify --backend vm` holds
multiple servers concurrently and needs a separate memory budget assessment.

## Which data is inventory?

The word “inventory” has two distinct API meanings here: Ironic's collected
hardware report and Placement's schedulable resource quantities.

| Data | How to inspect it | Meaning and source |
| --- | --- | --- |
| Redfish response | HTTP GET to the BMC emulator | What that management endpoint currently exposes about its virtual system |
| Ironic inspection inventory | `baremetal node inventory save` | Persisted report from an explicit inspection, with `inventory` and `plugin_data` |
| Ironic node `properties` | Selected fields from `baremetal node show` | Operational node attributes, supplied by enrollment, operators, or inspection processing |
| Ironic traits | `baremetal node trait list` | Scheduling capabilities; this project seeds GPU labels explicitly |
| Ironic ports | `baremetal port list --node` | Registered network ports used by Ironic; not necessarily every NIC observed by IPA |
| Placement inventory | `resource provider inventory list` | Quantities available for allocation, here one whole node |
| Placement allocation | `resource provider allocation show SERVER_UUID` | Resources reserved for a particular Nova server |

The lab seeds fake properties and GPU traits. VM node properties can include
such values as `cpu_arch=aarch64`, memory size, UEFI capability, and vendor
`Sushy Emulator`. Seeing a GPU trait does **not** prove hardware discovery found
a GPU. Real GPU discovery would require suitable physical devices and collector
support; turning discovered identifiers into your own trait naming policy is
an additional mapping step, performed by an operator or appropriate inspection
rules. See upstream [inspection rule processing](https://docs.openstack.org/ironic/2026.2/admin/inspection/rules.html).

## Inspect persisted IPA or Redfish inventory

Enter the outer VM on the Mac:

```sh
./lab shell --backend vm
```

The rest of this section runs **inside the outer VM** as `stack`. Define a
short helper that always uses Ironic's system-admin cloud:

```sh
. /opt/ironic-lab/cloud.sh
bm() { openstack --os-cloud devstack-system-admin baremetal "$@"; }
bm node list --long
NODE_UUID=replace-with-your-node-uuid
bm node show "$NODE_UUID" -f json \
  -c inspect_interface -c deploy_interface -c management_interface -c power_interface -c properties
bm node inventory save --help
openstack --os-cloud devstack-system-admin --os-baremetal-api-version 1.81 \
  baremetal node inventory save "$NODE_UUID" > /tmp/node-inventory.json
```

`inventory save` writes JSON to standard output with the installed client.
The endpoint requires Ironic API **1.81 or newer**. The installed lab supports
this command; older clients may require upgrading or consulting their help.
Do not substitute older standalone Inspector commands: this lab does not
install that client workflow.

**A 404 saying no node inventory record exists is expected when no inspection
has been recorded.** The current VM lab deploys using IPA and has
`inspect_interface=agent`, but that alone does not create a persisted inspection
report. An IPA deployment callback is evidence of deployment-agent activity,
not proof that an inspection inventory was saved. A failed command can leave
an empty redirected file; only run the JSON queries below after a successful
save. This distinction follows the [Ironic inventory API](https://docs.openstack.org/api-ref/baremetal/)
and [inspection data format](https://docs.openstack.org/ironic/2026.2/admin/inspection/data.html).

If a report exists:

```sh
jq 'keys' /tmp/node-inventory.json
jq '.inventory | keys' /tmp/node-inventory.json
jq '.inventory | {cpu, memory, disks, interfaces, system_vendor, boot}' /tmp/node-inventory.json
jq '.plugin_data | keys' /tmp/node-inventory.json
bm port list --node "$NODE_UUID" --long
```

IPA can report CPU architecture/count, memory, disks, network interfaces, and
system-vendor information. Optional collectors can supply additional data such
as PCI vendor/product identifiers in plugin data. Available keys depend on the
agent, collectors, and inspection interface. GPU model recognition and custom
GPU traits are not guaranteed by collecting PCI identifiers. Upstream explains
[IPA lookup, heartbeats, and collectors](https://docs.openstack.org/ironic-python-agent/2026.2/admin/how_it_works.html).

### Optional: collect an inspection report on an idle node

This is a separate, **state-changing VM-backend experiment**, not a read-only
query. It boots IPA to inspect hardware and temporarily removes the node from
the available pool. Perform it only after deleting its Nova server and waiting
for allocation release. Keep other clients from requesting that node during
the experiment, and inspect only one node at a time at the reduced RAM budget.
Never run `manage`, `inspect`, or `clean` on an active/associated node.

The following commands run in the same `stack` shell as above. Check the
prerequisites first:

```sh
bm node show "$NODE_UUID" -f json \
  -c uuid -c instance_uuid -c provision_state -c power_state \
  -c maintenance -c inspect_interface -c automated_clean
bm driver show redfish -f json -c enabled_inspect_interfaces
openstack resource provider usage show "$NODE_UUID"
bm node inspect --help
```

Proceed only if the node is unassociated (`instance_uuid` empty), `available`,
powered off, not in maintenance, has no whole-node usage, and uses the enabled
`agent` inspect interface. The current lab advertises `agent` and `no-inspect`;
Redfish power management does not imply that Redfish inspection is enabled.
If the prerequisites differ, resolve the configuration first rather than
changing interfaces on a running node. The node also needs a working IPA image,
provisioning network, and callback connectivity, as described in the upstream
[inspection procedure](https://docs.openstack.org/ironic/2026.2/admin/inspection/index.html).

Move the idle node to `manageable`, then run inspection:

```sh
bm node manage --wait 300 "$NODE_UUID"
bm node inspect --wait 2400 "$NODE_UUID"
bm node show "$NODE_UUID" -f json -c provision_state -c last_error
```

The installed client supports these bounded `--wait SECONDS` forms. Successful
inspection returns to `manageable`. The 2400 seconds is a client wait limit,
not a change to Ironic's server-side inspection timeout. A wait timeout does
not cancel the operation: inspect node state and `last_error` before doing
anything else. Do not issue `provide` while inspection is still running or
force a failed node into service.

After success, save and explore the report:

```sh
openstack --os-cloud devstack-system-admin --os-baremetal-api-version 1.81 \
  baremetal node inventory save "$NODE_UUID" > /tmp/node-inventory.json
jq '.inventory | {cpu, memory, disks, interfaces, system_vendor}' /tmp/node-inventory.json
jq '.plugin_data | keys' /tmp/node-inventory.json
bm node show "$NODE_UUID" -f json -c properties
bm node trait list "$NODE_UUID"
```

Compare the inspection facts with properties and GPU labels: the virtual
hardware report should not be treated as discovery of the simulated GPUs.
The inventory file may contain hardware identifiers and should be kept private.

To return a successfully inspected node to scheduling, check `automated_clean`
before proceeding. This project seeds it as `false`. In another configuration,
the `provide` transition can run automated cleaning, including disk-erasing
steps; do not use it on data you need to preserve without reviewing that policy.

```sh
bm node show "$NODE_UUID" -f json -c provision_state -c automated_clean
bm node provide --wait 2400 "$NODE_UUID"
bm node show "$NODE_UUID" -f json \
  -c instance_uuid -c provision_state -c power_state -c last_error
```

Wait for `available` and power-off before starting another node's inspection or
a Nova boot. Exit to the Mac and rerun the relevant `./lab candidates --backend
vm a100` query after Nova synchronizes. The commands and interfaces above have
been checked against installed CLI help; a complete inspection cycle is a
separate experiment from the deployment acceptance recorded in
[validation.md](validation.md).

## Read the Redfish endpoint

Redfish is out-of-band: it can expose data and accept management commands
without a guest OS running. In this lab its source is a virtual BMC backed by
libvirt, rather than a physical server's firmware. The emulator's model and
schema support determine which fields are present. A real BMC may expose
processor, memory, storage, NIC, firmware, and health information, but the
[Redfish inspection driver](https://docs.openstack.org/ironic/2026.2/admin/drivers/redfish.html)
does not receive every possible field from every implementation.

Continue in the same `stack` shell with `bm` and `NODE_UUID` set. Retrieve only
the non-secret endpoint fields, not a full credential-bearing `driver_info`:

```sh
bm node show "$NODE_UUID" -f json -c driver_info \
  | jq '.driver_info | {redfish_address, redfish_system_id}'
BMC_URL=$(bm node show "$NODE_UUID" -f json -c driver_info \
  | jq -r '.driver_info.redfish_address')
SYSTEM_PATH=$(bm node show "$NODE_UUID" -f json -c driver_info \
  | jq -r '.driver_info.redfish_system_id')
curl --fail --silent --show-error --location "${BMC_URL%/}/redfish/v1/" | jq .
curl --fail --silent --show-error --location "${BMC_URL%/}/redfish/v1/Systems/" | jq .
curl --fail --silent --show-error --location "${BMC_URL%/}${SYSTEM_PATH}" \
  | jq '{Id, Name, UUID, Manufacturer, Model, PowerState, ProcessorSummary, MemorySummary, Boot}'
```

These are GET requests only. Follow returned `@odata.id` links to explore the
resources actually advertised; missing fields or absent links are meaningful.
The emulator can redirect a domain-name path to its canonical system UUID;
`--location` follows that redirect so `jq` receives JSON rather than an HTML
redirect page.
The system path identifies the **libvirt system**, not necessarily the Ironic
node UUID. Compare the exposed CPU and memory with `properties` and any saved
inspection report, allowing for different schemas and collection times.

If your emulator requires authentication, `curl` returns 401. Add
`--user "$BMC_USER"` after setting `BMC_USER` to the configured Redfish username;
curl prompts for its password, keeping it out of command history. BMC
credentials are separate from Keystone credentials. Use your installation's
configured BMC credentials; do not disable authentication to make the example
work. Do not paste full `driver_info`, `driver_internal_info`, configuration
files, or logs into public reports: they can contain credentials or agent tokens.
The upstream [sushy-tools dynamic emulator guide](https://docs.openstack.org/sushy-tools/latest/user/dynamic-emulator.html)
describes this libvirt-backed management interface.

A Redfish GET is a current management response. Ironic's persisted inventory is
an inspection snapshot, and can be absent or older. Having
`management_interface=redfish` does not mean that inspection used Redfish: the
current lab uses `inspect_interface=agent`. Redfish inspection and IPA inspection
are alternative sources with different visibility, not interchangeable reports.

## Log in and watch provisioning

For an interactive VM, add `--key-name YOUR_KEYPAIR` to the server-create
command, using a Nova keypair whose private key you possess. If you need a new
key, run this **inside the outer VM's `stack` shell**, with `cloud.sh` sourced.
Use a new keypair name if `learn-key` already exists. Nova returns the generated
private key once; save it in a new private temporary directory:

```sh
KEY_DIR=$(mktemp -d /tmp/ironic-lab-key.XXXXXX)
chmod 700 "$KEY_DIR"
(umask 077; openstack keypair create learn-key -f value -c private_key > "$KEY_DIR/id")
```

After deleting any earlier `demo-a100` and waiting for release, create the next
test from that same shell. Replace `IMAGE_UUID` as before:

```sh
openstack server create demo-a100 --flavor lab-a100 --image IMAGE_UUID \
  --network private --key-name learn-key --wait
openstack server show demo-a100
```

Copy its fixed IP and connect from the outer VM:

```sh
ssh -i "$KEY_DIR/id" cirros@GUEST_FIXED_IP
# In the final guest:
uname -a
ip addr
df -h
```

The key file above is inside Lima, not on your Mac. Keep the shell variable and
file until you finish logging in; do not share its contents. After deleting
the server, `openstack keypair delete learn-key` removes the API keypair record;
you can also remove your temporary private-key file. Alternatively, use the
CirrOS console's documented login. With no
injected key, a Nova `--password` is not a universal guest password-setting
mechanism: the image must implement the relevant metadata or customization
behavior. The final guest's cloud-init/CirrOS initialization is separate from IPA.

From the `stack` shell in the outer VM:

```sh
sudo virsh list --all
sudo virsh console DOMAIN_NAME
sudo journalctl -b -u 'devstack@ir*' --since '15 minutes ago' --no-pager
```

Use the Redfish system UUID and `sudo virsh domuuid DOMAIN_NAME` to establish
which domain belongs to the selected node rather than guessing from names.
The serial-console escape is Ctrl+]. Watch the temporary IPA boot, deployment,
and subsequent guest boot; logs can contain private deployment data, so filter
and redact before sharing. IPA runs in RAM and its local environment disappears
on reboot, whereas the deployed image and your guest files reside on the disk.

For a repeatable check with logs and SSH validation already wired up, exit to
the Mac and run:

```sh
./lab boot-check --backend vm -- --profile a100 --cycles 1
```

That checks provisioning; the Placement allocation and Ironic `instance_uuid`
checks above explain **which** machine it used. Together they connect the
scheduling decision to a real deployment without pretending the GPU labels
came from physical GPU devices.
