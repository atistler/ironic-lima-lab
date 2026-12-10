# Validation record

The fake and backing-VM acceptance checks below have passed. Initial RAM
settings are not measured minima; M1/TCG and Cinder attachment remain untested.

## Host and first boot

The development host is an Apple M4 Mac with 24 GiB RAM and Lima 2.2.1.
The `ironic-fake` Ubuntu 24.04 ARM64 guest boots with VZ, four CPUs, 8 GiB
RAM, an 80 GiB disk, no shared host mounts, and no swap. Lima verified the
configured Ubuntu image checksum during creation.

The initial guest used approximately 348 MiB before package installation.
This measurement does not describe OpenStack memory consumption.

## Installation findings

Ironic's stable/2026.2 package lists include `syslinux` and x86 UEFI packages
that are unavailable on Ubuntu ARM64. Bootstrap applies an architecture patch
to those lists and records the source diff in the guest state directory.
The patched package installation has passed that failure point.

A full Nova clone failed with a TLS disconnect. A shallow stable-release
checkout succeeded. Subsequent DevStack downloads use depth one and a
600-second timeout.

Neutron's reduced-capability privilege helper could not traverse the default
`0750` stack home. A capability-drop import reproducer failed at `0750` and
passed at `0755`; the exact failed `neutron-ovs-cleanup` command then succeeded.
Bootstrap now sets this directory to `0755`; lab-state and credentials retain
their restricted permissions.

Retries of an incomplete installation must stop existing DevStack units before
running `stack.sh` again. Otherwise retained Neutron workers use databases
that the retry recreates, producing an empty VXLAN allocation pool despite a
correct configured range. Completed installations use the resume path instead.

The Ironic conductor requires a thread-pool minimum derived from its power-sync
and periodic concurrency. A 16-thread pool with default concurrency failed
startup. With power-sync workers set to two, periodic workers to two, and the
reserved percentage to zero, the 16-thread pool starts and registers
`fake-hardware`. This is one conductor service with a small thread pool.

Nova API, Placement, and Neutron's OVS/L3/DHCP/metadata agents have started.
Guest memory was approximately 2.9 GiB at that stage, without swap. The
completed 8 GiB service and scheduler results are recorded below.

The fake backend subsequently completed DevStack installation with no failed
units. Glance checksum upload/download, Cinder create/delete, a real Horizon
admin login, and Neutron agent/namespace/route checks passed at 8 GiB. A running
snapshot used approximately 5.1 GiB with 2.6 GiB available; OOM kills and swap
traffic were zero. These are observations, not a minimum-memory claim.

Full fake-backend scheduling acceptance subsequently passed at 8 GiB:

- Two A100 requests selected A100 nodes; a third failed with `ERROR` and
  `NoValidHost` after matching capacity was exhausted.
- Two H100 requests selected H100 nodes; a third failed with `ERROR` and
  `NoValidHost` after matching capacity was exhausted.
- The impossible A100/count-eight trait combination failed with `ERROR` and
  `NoValidHost`.
- Each successful server held exactly one `CUSTOM_BAREMETAL:1` allocation on
  its selected Ironic node. Cleanup removed the test servers and allocations
  and returned their nodes to `available` without an associated instance.

These results establish fake scheduling behavior at 8 GiB. Fake `ACTIVE`
state does not establish PXE, IPA deployment, image writing, or guest login.

Initial fake-node enrollment leaves power state unknown. Nova reserves the
whole inventory in that state, so seeding explicitly simulates power-off and
waits for unreserved capacity. Nova's cell host discovery must also run after
the first nodes are registered. The earlier scheduler attempt correctly
failed with `NoValidHost` while these prerequisites were missing.

DevStack's default images combined with the explicit disk image produced
several CirrOS images and duplicate disk names. New installs disable default
images; helpers select the exact ARM64 disk and validate its format and hashes.

The CirrOS 0.6.3 ARM64 disk image contains a GPT EFI system partition and
`EFI/BOOT/bootaa64.efi`. Its virtual disk is 112 MiB. This establishes it as
a candidate for UEFI boot; the completed four-boot baseline below subsequently
proved deployed boot and SSH.
Ubuntu's packaged `snponly.efi` is x86-64; the backing-VM path must use native
ARM64 GRUB PXE binaries.
Ironic's bootfile is explicitly `bootaa64.efi`, and bootstrap patches the ARM
TFTP copy to use network GRUB instead of disk GRUB. The resulting source diff
is recorded with the installation.

Stable ARM64 IPA artifacts are unavailable at the upstream release URL.
VM mode records and verifies the published master artifact's SHA-256 values
and build manifests. Compatibility with the selected cloud release remains
validated for the recorded artifact by the four-boot baseline below. A new
artifact would require fresh acceptance.

## Smaller storage profile

Fresh installations now use a 40 GiB sparse Lima disk in either backend and
a 5 GiB Cinder backing pool. The existing fake installation retains its original
80 GiB outer disk and 20 GiB Cinder pool; no existing storage was shrunk.
Its actual host disk use measured approximately 8.9 GiB. A separate VM backend
was initially estimated to add 11–15 GiB of host disk use. The installed VM's
Lima disk occupies approximately 11 GiB on the host. Host free space was
16 GiB after installation; a November 13 snapshot was 38 GiB. The host had 23.4 GiB free when the smaller profile was selected; these
are snapshots at different times, rather than a controlled before/after test.

Host preflight now requires 20 GiB free for a fresh installation and 5 GiB for
resuming an existing lab. Sparse files consume space as they grow; these guard
thresholds and estimates do not establish a measured disk minimum. The VM
backend has now completed a fresh installation with the reduced profile;
the four-boot deployment baseline and the recorded service operations have
passed. The later bounded storage-growth check is recorded below.

## 6 GiB service, scheduling and persistence results

After reducing the fake control plane to 6 GiB, service acceptance and the full
scheduling suite passed. This includes Glance checksum roundtrip, Cinder
lifecycle, Horizon login, Neutron agents/namespaces/routes, matching A100/H100
whole-node allocations, exhausted and impossible requests returning
`ERROR` / `NoValidHost`, and cleanup.

Retained-resource persistence also passed: the Nova server kept the same
Ironic-node association and whole-node allocation, the Glance image checksum
was unchanged, and the retained Cinder volume remained `available`. The fake
server reconciled to `SHUTOFF` after restart; an explicit `server start`
restored `ACTIVE` with its node association and allocation unchanged. The
installed `FakeDeploy.deploy` is a no-op that never powers on the node;
Nova reconciles the server to the recorded power state. The fake power driver
reads that state from the node database. This behavior is not a persistence
failure: the association and allocation remained intact.

A 6 GiB snapshot reported 5.568 GB used and 628.9 MB available, with zero OOM
kills, zero swap activity and zero memory-pressure averages. The samples are
recorded in `memory-6g.log` inside the guest state directory. This supports the
observed 6 GiB runtime result, not a claim that 6 GiB is the minimum. Fresh fake
installations retain the tested 8 GiB installation default; a fresh install at
6 GiB has not been tested. The existing fake VM's saved 6 GiB runtime setting
is preserved.

The first reboot exposed a Neutron RPC startup race: DevStack units lacked
startup ordering after RabbitMQ. RPC, L3 and DHCP services were manually
restarted before the passing checks above. The fix adds a
`devstack@.service.d` systemd drop-in initially with `Requires` and `After` dependencies
on MySQL, RabbitMQ and Open vSwitch. The second reboot with the fix passed:
`up` preserved all six nodes, and service acceptance passed without manual
restarts. Service recovery took approximately two minutes. During automatic
recovery, DHCP recovered at 15:30:55 and an HA-count RPC timeout was followed
by a successful retry at 15:31:06.

Host evidence is in `/tmp/ironic-fake-services-6g.log` and
`/tmp/ironic-fake-verify-6g.log`. Additional service evidence is under
`/opt/stack/lab-state/acceptance/20261110T202502Z-d4273a/` in the guest. The
corrected reboot's service log is `/tmp/ironic-fake-services-reboot.log`, with
guest acceptance evidence at
`/opt/stack/lab-state/acceptance/20261110T203315Z-340de6/`.

## VM installation and initial network boot

A fresh VM-backend installation completed with the 40 GiB sparse outer disk
and 5 GiB Cinder pool. The guest root filesystem reported 9.7 GiB used out of
38 GiB. This is guest filesystem use, distinct from actual host sparse-file
allocation. Nested KVM was exercised successfully through `/dev/kvm`.

Glance checksum upload/download and a 1 GiB Cinder volume create/delete have
passed on this VM installation. Real Horizon admin login also passed, with
evidence under `/opt/stack/lab-state/acceptance/20261111T193709Z-543fbf/`.
These results validate those service operations on the smaller fresh-install
storage profile. Real-node deployment subsequently passed the baseline below;
the later bounded storage-growth check is recorded below.

The upstream dnsmasq checkout used a `git://` transport that needed replacing.
Bootstrap now uses a shallow HTTPS checkout of tag `v2.91rc5`; the recorded
commit is `5990074ab0d125e84f8f48a94cee57abe5e54f7d`. Retry handling checks
the installed dnsmasq binary's version in addition to the patch marker, so a
marker alone does not incorrectly suppress a required rebuild.

A diagnostic A100 deployment at 4096 MiB per backing node reached CirrOS.
Real SSH login, writable-root inspection and a Nova metadata UUID matching
the server passed. Console output established the ARM UEFI DHCP/PXE chain:
`bootaa64.efi` shim, `grubaa64.efi`, network GRUB and the EFI Linux stub.
This diagnostic required a manual reset and removal of an unused NIC, so it
is not an unassisted full-acceptance pass.

Outbound HTTP failed because guest DNS was unavailable. Neutron dnsmasq was
trying to use `127.0.0.53`, which was not available in its network namespace.
The DHCP-agent configuration now sets `dnsmasq_local_resolv=False` and derives
`dnsmasq_dns_servers` from non-loopback entries in
`/run/systemd/resolve/resolv.conf` (currently `192.168.5.2`). An actual DNS
query to `10.42.0.2` from the qrouter namespace now passes; final-guest outbound
acceptance still needs the complete boot check.

The backing-node configuration now requests one NIC through
`IRONIC_VM_INTERFACE_COUNT=1`, removing the unused NIC that delayed IPA.
The ARM serial console uses `IRONIC_TTY_DEV=ttyAMA0,115200`.
At that stage, all 43 host-side tests and shell syntax checks passed after
these configuration fixes. The current suite count is recorded below.

The unassisted default four-boot baseline has passed at 4096 MiB per backing
node: two cycles each for A100 and H100. All four cycles passed real IPA and
image-write evidence, SSH login, metadata UUID identity, outbound access and
cleanup. The command exited successfully. Its host log is
`/tmp/ironic-vm-boot-4g.log`, with per-profile/per-cycle guest evidence under
`/opt/stack/lab-state/acceptance/20261111T195029Z-ac726f/`.
This establishes the baseline, not the smallest deployable backing-node RAM.

The optional HTTP IPA path passed one complete 4096 MiB A100 boot, including
IPA/image-write evidence, SSH, metadata, outbound access and cleanup. The
command exited successfully; its host log is `/tmp/ironic-vm-http-4g.log`
and its guest evidence is `20261112T013514Z-838e89`. This path uses the same
locked IPA checksums and GRUB PXE boot chain as the baseline; only IPA artifact
transfer changes to HTTP. It remains optional: fresh installations still use
the original TFTP transfer path.

The HTTP A100 trial took approximately 12 minutes compared with approximately
7 minutes for TFTP. HTTP was slower in this measurement, so the exact saved
Ironic configuration was restored and the conductor restarted on TFTP. The
helper remains an optional tested transfer alternative, not a demonstrated
speed improvement.

The initial 3072 MiB HTTP trial was interrupted with SIGINT before a RAM result
was available. Server/keypair cleanup completed and both nodes returned to
`available`. This interruption is not a RAM failure.

The first 3072 MiB TFTP trial passed two A100 boots and one H100 boot. The
immediate H100 redeployment then failed with `NoValidHost` before boot;
Placement reported no candidates in the journal. This is a scheduling-readiness
failure, not a measured RAM failure. Positive requests now wait up to 180 seconds
for Placement readiness and save `placement-before-create.json`.

The gated 3072 MiB TFTP rerun passed all four boots: independent A100 and H100
processes completed two cycles each, both exiting zero. The result is recorded
in `/opt/stack/lab-state/trial-3072-fbf758bf-result.json`, with
`negative_requests: true`. The root memory sampler uses systemd unit
`lab-memory-3g` and records `memory-vm-backing-3g.log` through
`guest/sample-memory.py`. The first 2048 MiB attempt was blocked before boot
by a missing metadata-agent heartbeat and restored the nodes to 3072 MiB.
This initial attempt is inconclusive for RAM sizing.

The healthy 2048 MiB retry failed on both backing nodes during IPA startup.
Both console logs report `Initramfs unpacking failed: write error`, then free
341756K of initrd memory and panic with
`VFS: Unable to mount root fs on unknown-block(0,0)`. Evidence is in
`/opt/stack/lab-state/sizing-2048-1794576909/node-0-console.log` and
`node-1-console.log`. Negative GPU scheduling checks passed. This is an
observed initramfs-unpacking failure, not proven OOM; an initramfs/tmpfs limit
remains a possible cause.

The panicked acceptance processes received SIGINT so their `finally` cleanup
could run and the sizing runner could restore 3072 MiB. Under the ordered
stop-at-first-failure rule, 1024 and 512 MiB were not attempted. Retain 3072 MiB
for the current locked IPA image and boot configuration; this does not establish
a universal Ironic RAM minimum. The 12 GiB outer-VM restart, persistence and
final four serial boot checks have now passed.

A further resume defect was found and fixed: starting services through a unit
glob omitted unloaded inactive units. The resume path now explicitly enumerates
installed unit files before starting the DevStack services.

On November 13, an unattended MySQL package upgrade at 06:57:26 propagated a
stop through the original `Requires=mysql` relationship. MySQL restarted at
07:02:32 while the OpenStack APIs remained stopped. Bootstrap now uses `Wants`
for MySQL, RabbitMQ and Open vSwitch, with `After` ordering for the same
services. After applying the revised rule live and restarting MySQL,
`keystone`, `ir-cond` and `n-cpu` stayed active, token issuance succeeded,
and all four Neutron agents were alive. This validates the revised dependency
behavior during a database restart.

The November 13 guest-root snapshot is 12 GiB used of 38 GiB, with 26 GiB
free. This supersedes the installation-time 9.7 GiB-used snapshot for current
usage; it remains distinct from host sparse-file allocation.

While both VM nodes were occupied, extra A100 and H100 requests and the
impossible-trait request each reached `ERROR` with `NoValidHost`, had no
Placement allocation, and passed owned-resource cleanup. These negative
scheduling checks passed independently of the RAM sizing verdict.

## 12 GiB outer-VM runtime and restart

The VM backend now runs with saved outer memory of 12 GiB and backing-node
memory of 3072 MiB; `local.conf` also records 3072 MiB. Fresh-install defaults
remain separate from this measured runtime profile.

The live persistence helper passed after an outer restart. The original server
`eb82480a-5ae5-47f9-bb49-56b6773fd079` retained its Ironic node association and
whole-node Placement allocation. Glance SHA256 and the available Cinder volume
matched, and SSH confirmed the original guest-disk marker. Evidence is
`/opt/stack/lab-state/persistence-check-12g.log` and `persistence-check.json`.
Owned persistence resources were then cleaned up. The helper has seven local
tests in addition to this live proof.

Glance checksum roundtrip and a 1 GiB Cinder volume lifecycle passed at 12 GiB.
Horizon login evidence is `20261113T141535Z-2844c9`; Neutron evidence is
`20261113T141537Z-9f45e3`, with all four agents, router namespace and outbound
route checks passing. No systemd units were failed.

An unused standalone `tftpd-hpa` service conflicted with xinetd on UDP port 69
after boot. It was disabled and its failed state reset. Resume now checks that
xinetd has an enabled TFTP configuration before disabling the standalone
service.

The November 13 serial check in `boot-final-12g.log`, evidence
`20261113T141604Z-e6e523`, was interrupted. The subsequent parallel trial
`trial-3072-9db8c8ff-result.json` recorded exit 1 for both profiles after BUILD
timeouts; negative requests passed. Neither run establishes a deployment pass
at the 12 GiB outer budget.

On December 4, resume exposed an unloaded `tftpd-hpa` unit: unconditional
`reset-failed` aborted startup after disabling the generated SysV service.
A behavior regression reproduced the abort; checking `is-failed` before
resetting passed and allowed startup to finish. Initial service acceptance
passed Glance, Cinder, and Horizon but found the OVS agent down. A later
heartbeat check found all four required agents healthy.

The resumed deployment then exposed a distinct PXE failure. DHCP returned the
correct boot server and filename, but TFTP replies timed out. DevStack's
installation loads `nf_conntrack_tftp` / `nf_nat_tftp` and adds a router raw
PREROUTING `CT --helper tftp` rule; these were absent after reboot. Resume
now restores the modules and idempotent rule on the router attached to the
private network. It resolves that router from the network's router-interface
ports rather than selecting the first namespace. A regression failed without
the helper restoration and passed with it. The blocked checks were interrupted
and their owned resources cleaned before a fresh test.

## Final 12 GiB deployment acceptance

The corrected TFTP run exited zero on December 5 (UTC): two serial deployments
each for A100 and H100, at 12 GiB outer RAM and 3072 MiB per backing node.
All four passed node-specific IPA callback and image-write evidence, SSH,
matching Nova metadata UUID, outbound HTTP/DNS, whole-node allocation and
owned-resource cleanup. Evidence is
`/opt/stack/lab-state/acceptance/20261205T032107Z-a62ff7/`, with host log
`/tmp/ironic-vm-acceptance-tftp-dec05.log`.

While the matching node was occupied, an additional A100 request and an
additional H100 request each failed with `ERROR` / `NoValidHost` and zero
Placement allocations. The impossible trait combination did likewise.
All three were deleted; evidence is `negative-dec05.json` in guest lab state.

The two-hour sampler recorded 720 samples, a minimum of 4,113,444 KiB
available memory, zero OOM kills, and no swap-in or swap-out counter increase.
The highest recorded memory-pressure `avg10` was 0.51. Evidence is
`memory-dec05.log` in guest lab state. This establishes the tested serial
deployment budget, not a minimum or a concurrent-deployment capacity claim.

On December 6 (UTC), the final reviewed helpers were synced and `up` completed
without recreating the lab. Both nodes were `available`, unassociated and
powered off; no Nova servers remained. All four required Neutron agents were
alive and enabled, with zero failed systemd units. The persisted runtime
profile is two nodes, automatic KVM selection and a 2400-second client/Ironic
callback deadline.

## Bounded storage growth

On December 6 (UTC), a 256 MiB random Glance image was uploaded and downloaded;
SHA-256 matched. A dedicated 1 GiB Cinder thin volume reached `available`
without attachments. Both resources and both temporary payload files were
deleted, with no cleanup failures. Evidence is
`/opt/stack/lab-state/lab-storage-growth-fb063bf24a79/result.json`.

Guest-root used space was 13,897,117,696 bytes before the check,
14,971,174,912 bytes during it, and 13,897,564,160 bytes after cleanup.
The during-check delta includes the image, upload/download files and service
activity. Cinder's thin-pool data use remained 0.00%; its metadata moved from
10.60% to 10.64% and returned to 10.60%. This validates bounded Glance data
growth and Cinder lifecycle, not Cinder block writes, attachment, boot from
volume, pool exhaustion or maximum storage capacity.

## Final source checks and limits

All 92 host-side tests passed using `python3 -m unittest discover -s tests -v`.
Bash syntax checks passed for all shell helpers. These cover Placement
readiness, ownership and interrupted creation, partial seed recovery,
maintenance holds, allocation interpretation, redirects, runtime deadlines,
and acceptance, persistence and resizing helpers. Offline tests are separate
from the live deployment evidence above.

The host is M4 with nested KVM. The M1/M2 explicit TCG path is implemented
but has not been exercised on that hardware. Fresh defaults remain 8 GiB for
fake mode and 16 GiB / 4096 MiB backing nodes for VM mode; the retained tested
runtime profiles are 6 GiB fake and 12 GiB / 3072 MiB VM. Fresh installations
at those lower runtime sizes have not been tested.

Guest installation evidence lives in `/opt/stack/lab-state/`, including
`bootstrap.log` and `memory-samples.log`. Runtime credentials are private and
are intentionally excluded from the repository.


## AMD MI350P profile extension (December 6, 2026)

Added model-only `CUSTOM_GPU_AMD_MI350P` and the `lab-mi350p` flavor. No GPU
count is assumed. Fake mode appends two MI350P nodes after its existing six;
VM layouts cycle A100/H100/MI350P, preserving the default two-node A100/H100
layout. Verification and the boot-check CLI cover configured GPU profiles.
The expanded offline suite passes all 98 tests, including model-only extra
specs, candidate filtering, maintenance-safe trait replacement, layout and
boot-check profile selection, and three-profile exhaustion/cleanup behavior.

The running two-node VM lab was reseeded successfully: existing A100/H100
nodes were preserved and the MI350P flavor was created with the expected
whole-node resource request and required model trait. The initial MI350P
candidate query exposed an unregistered Placement trait; seeding now registers
all managed traits idempotently even when a model has no nodes. The follow-up
query passed and returned an empty candidate set in this two-node layout. The two
new fake nodes and a three-node VM deployment have not been exercised live;
prior four-boot results apply to A100/H100, not MI350P GPU hardware or drivers.

## MI350P backing VM expansion (December 8, 2026)

Expanded the retained lab in place to three nodes. The outer Lima VM now has
15 GiB RAM; each backing VM has one vCPU, 3072 MiB RAM and its own sparse
5 GiB qcow2 disk. `latch-arm64` was stopped with the user's prior authorization;
its disks were retained. The original A100/H100 node UUIDs and backing disks
were preserved:

| Profile | Ironic name | Ironic UUID | Libvirt domain |
| --- | --- | --- | --- |
| A100 | `lima-vm-1` | `26bcb3a6-d5b5-4366-8fbb-bce21d9a1832` | `node-1` |
| H100 | `lima-vm-2` | `45564e50-8a61-49de-b989-4587af9dd704` | `node-0` |
| MI350P | `lima-vm-3` | `b8858087-d14f-4875-92af-8a931a7c7f24` | `node-2` |

The expansion helper journals new resource identities before mutation and
refuses conflicting or busy resources. Its new Ironic UUID sorts after the
existing two, preserving the seeder's profile assignments. Host settings,
guest runtime configuration and DevStack's `IRONIC_VM_COUNT` are all three.
Normal seeding completed, publishing MI350P's trait and unreserved whole-node
inventory through Nova. Re-running the completed enrollment succeeded without
recreating its disk, domain or Ironic node. All 111 offline tests passed,
including 13 expansion tests; the installed client uses neither `--unmask`
nor `node list --detail`.

Live three-profile scheduling verification passed. Nova selected the A100,
H100 and MI350P nodes listed above, with exactly one `CUSTOM_BAREMETAL`
allocation on each matching provider. With all three servers held concurrently,
an additional request for each occupied profile failed with `NoValidHost` and
no allocation. The incompatible-trait request also failed as expected. Cleanup
removed every test server and returned all three nodes to available. Evidence:
`/opt/stack/lab-state/mi350p-scheduling-dec08.log`.

The separate MI350P boot check also passed one complete deployment/login/delete
cycle, including real IPA callback, image writing, SSH login, matching Nova
metadata UUID, outbound HTTP and cleanup. Its evidence directory is
`/opt/stack/lab-state/acceptance/20261208T064242Z-943b0b/`, and its captured output
is `/opt/stack/lab-state/mi350p-boot-dec08.log`. The deployment used nested KVM
on the running `6.8.0-151-generic` outer kernel; no kernel rollback or manual
backing-VM reset was needed.

A normal `./lab up --backend vm` resume then completed successfully and
preserved all three configured nodes. Final checks found no Nova servers,
all three Ironic nodes available with no maintenance holds or instance UUIDs,
all backing VMs powered off, all four Neutron agents alive and enabled, zero
failed systemd units and no kernel OOM-kill reports since the outer VM boot.
The final offline suite passed 111 tests and `git diff --check` was clean.

## December 10: 12 GiB with three serial GPU deployments

At the user's request, the stopped `ironic-vm` was explicitly resized from
15 GiB to 12 GiB. The three backing nodes retained 1 vCPU, 3072 MiB RAM and
their existing disks and identities. The unrelated 8 GiB `latch-arm64` remained
running throughout; its host-agent PID was unchanged at 9537. The workspace's
saved VM memory now matches Lima's 12 GiB configuration. The pre-trial settings
are preserved in ignored `.state/vm/settings-before-serial12.json`.

One serial deploy/login/delete cycle passed for each of A100, H100 and MI350P.
Each request selected the matching Ironic node and consumed one whole-node
`CUSTOM_BAREMETAL` allocation. All three cycles included IPA callback and image
write evidence, SSH, matching Nova metadata UUID, outbound HTTP/DNS, and owned
resource cleanup. The runner sampled domain power state every five seconds:
the maximum number of active backing VMs was one. It finished with no running
backing domains and no Nova servers after 1873 seconds (about 31 minutes).

Evidence inside the guest:

* `/opt/stack/lab-state/serial12-20261210T150826Z/summary.json`
* `/opt/stack/lab-state/serial12-20261210T150826Z/runner.log`
* `/opt/stack/lab-state/serial12-20261210T150826Z/domains.jsonl`
* `/opt/stack/lab-state/serial12-20261210T150826Z/memory.jsonl`
* `/opt/stack/lab-state/serial12-20261210T150826Z/acceptance/20261210T150828Z-7c7f56/`

The 188 ten-second memory samples had a minimum `MemAvailable` of 4,590,324 KiB
(about 4.4 GiB), zero OOM kills, and maximum memory PSI `avg10` of 0.00. The
outer Linux VM has no swap configured. macOS did use swap: spot checks showed
roughly 7–9 GiB used, fluctuating during the run. Those checks do not establish
a continuous host swap rate or peak. This is a passing serial trial with the
recorded artifact and software, not a proven minimum or a simultaneous-IPA
deployment result.

Per the user's preference, host preflight now reserves 2 GiB for macOS. New
`--allow-memory-overcommit` explicitly permits starting below either the host
reserve or the all-backing-nodes memory budget, with warnings. It preserves
disk-space, identity and accelerator checks and is not persisted as a blanket
override. Starting this retained three-node lab at 12 GiB therefore uses
`./lab up --backend vm --allow-memory-overcommit`. The offline suite passed
112 tests, including the reserve boundary and override checks.

The beginner guide's Placement usage/inventory and Ironic port queries were
verified read-only against this lab. Redfish GETs also worked; domain-name
system paths returned a 307 redirect to their canonical libvirt UUID, requiring
`curl --location` before parsing JSON. `baremetal node inventory save` is
installed, but A100 returned 404 for an absent inspection record despite its
successful IPA deployment. The configured inspection interface is `agent`;
the documented optional inspection lifecycle has verified CLI syntax but was
not performed during this deployment trial.

A subsequent stop/start through `./lab up --backend vm
--allow-memory-overcommit` completed, retaining 12 GiB and all three node
identities. `latch-arm64` remained running with host-agent PID 9537. An idle
post-restart snapshot, with all backing domains shut off, showed about 5.1 GiB
used and 6.6 GiB available in Linux. Service cgroups attributed approximately
3.9 GiB to DevStack, 640 MiB to MariaDB, and 142 MiB to RabbitMQ. These cgroup
figures include accounted cache and are approximate, not an additive breakdown
of `free` output. The 12 GiB is the outer VM's capacity, not continuous service
consumption; each powered-on backing VM adds its configured 3 GiB budget plus
virtualization overhead within that capacity.

## December 10: smaller service profile

The retained installation now uses a small service profile without removing
Nova, Placement, Keystone, Ironic, Glance, Cinder, Horizon, or Neutron's OVS,
L3, DHCP and metadata agents. `tune-services.py` applies it on fresh installation
or an idle resume, preserving private originals under
`/opt/stack/lab-state/service-tuning-originals/`. It defers changes while Nova
servers or backing domains are present and sets no hard memory limit.

Changes include `MALLOC_ARENA_MAX=2` for DevStack units, one Redfish emulator
worker with two threads, and Neutron `rpc_state_report_workers=0` alongside
`rpc_workers=1`. The installed ML2 plugin registers its agent-report consumer
on the remaining RPC worker; disabling the separate report worker therefore
retains heartbeat handling. MariaDB now has Performance Schema disabled,
256 maximum connections, a 512-entry table cache, and a 1 MiB MyISAM key buffer.
The existing 16 MiB InnoDB buffer pool was already small and was retained.
Disabling Performance Schema removes its advanced SQL instrumentation, not
ordinary database access. A post-change spot check found 77 connected sessions
and a maximum of 78 since restart, against the new 256 limit.

All 22 DevStack service units became active after applying the profile. The
OVS agent used its five-minute graceful stop allowance; the helper now allows
ten minutes for a restart command. Glance checksum upload/download and Cinder
volume create/delete checks passed. Horizon admin login passed with evidence
at `/opt/stack/lab-state/acceptance/20261210T171129Z-b9e540/`. The offline suite
passed 116 tests. These API checks alone do not establish that a smaller
backing VM can deploy the locked IPA image.


## December 10: 2 GiB backing VMs with the smaller service profile

The retained three-profile lab passed a full serial boot/login/delete cycle
for A100, H100, and MI350P at 12 GiB outer RAM and 2048 MiB per backing VM.
Evidence is under `/opt/stack/lab-state/lowmem2-20261210T170712Z/`:
`summary.json`, `memory.jsonl`, `domains.jsonl`, and per-profile acceptance
results. All three verified IPA callback, image write, the expected Ironic node,
SSH, instance metadata, and outbound HTTP. The runner completed in 2478 seconds
(about 41 minutes), observed at most one backing VM powered on, and left no
Nova servers or running backing domains.

The locked IPA artifact is about 334 MiB compressed and expands to about
903 MiB of archive data. The previous 2048 MiB failure was an initial-filesystem
unpacking error. This trial used `rootfstype=ramfs` to avoid the default initial
tmpfs size limit. That option does not reduce the expanded image's actual RAM
usage. The Ironic callback/deployment deadline is now 3600 seconds; a longer
timeout alone would not have fixed the unpacking failure.

Across 248 memory samples, minimum outer `MemAvailable` was 4,910,160 KiB
(about 4.68 GiB), and the outer OOM-kill counter stayed at zero. These are
outer-Linux measurements, not macOS memory pressure measurements. The lab
left `latch-arm64` running at 8 GiB. The outer VM remains 12 GiB; reducing a
backing VM's configured ceiling from 3 to 2 GiB does not imply a full 1 GiB
reduction in actual resident memory for an otherwise identical IPA image.

The tested settings are saved on the host and in guest configuration, with
private pre-change copies retained. Fresh-install defaults remain unchanged;
this result applies to the retained locked artifact and serial deployments.
Explicit IPA inspection and persisted inspection inventory were not exercised
by these deployment checks. Concurrent deployments require separate validation.

Normal `./lab up --backend vm` then completed without a memory override,
reported the small service profile unchanged, and preserved all three node
UUIDs. `latch-arm64` retained host-agent PID 9537. No systemd units were failed.
The final idle snapshot (`idle-final.json`) showed 5408 MiB used and 6526 MiB
available, with no outer swap configured. Cgroup accounting was approximately
4379 MiB DevStack, 302 MiB MariaDB, 150 MiB RabbitMQ, and 179 MiB Apache.
MariaDB RSS was 311 MiB versus about 531 MiB before tuning, a reduction of
roughly 220 MiB. Whole-VM usage did not fall in this warmed snapshot; service
activity and accounted caches vary, so these figures do not establish an
aggregate idle-memory saving. They also are not an additive decomposition of
Linux `free` output. All required services remain enabled.

## December 10: interrupted 10 GiB outer-VM experiment

The outer Lima VM was reduced to 10 GiB while keeping all three 2048 MiB
backing domains and the 3600-second deployment deadline. Startup completed,
KVM remained available, and the existing Ironic node UUIDs were preserved.
Horizon admin login, a Glance checksum upload/download, and a 1 GiB Cinder
volume create/delete cycle passed at this budget.

The user stopped the serial GPU deployment experiment during the first
profile, before any complete boot/login result. The acceptance process was
interrupted and cleaned up its temporary Nova server and backing domain.
`summary.json` records return code -2, at most one powered-on backing VM,
396 seconds elapsed, and no remaining servers or running domains. Evidence is
under `/opt/stack/lab-state/serial10-20261210T180859Z/`. The partial 40-sample
memory trace showed no outer OOM kills, but does not validate deployment at
10 GiB. The last fully validated serial profile remains 12 GiB outer RAM.

The local saved outer size remains 10 GiB, requiring
`./lab up --backend vm --allow-memory-overcommit` on a stopped instance because
the launcher budgets for all three backing VMs running together. Local state
and trial scripts are ignored by Git. `latch-arm64` was left running throughout;
at the start of this trial Lima reported it at 4 GiB, with host-agent PID 98134.
Host memory sampling stopped with the experiment.
