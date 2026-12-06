# Ironic Lima implementation plan

**Goal:** A local, repeatable DevStack lab for Nova/Placement trait selection,
with fake hardware and optional ARM64 backing VMs.

**Architecture:** A Python standard-library host CLI owns two isolated Lima
instances. Guest bootstrap uses the upstream Ironic DevStack plugin for
OpenStack and virtual BMCs. Guest helpers seed scheduling profiles and perform
bounded acceptance exercises with owned-resource cleanup.

**Spec:** [Approved design](../specs/2026-11-10-ironic-lima-design.md).

## Constraints

Preserve unrelated VMs, stopped lab disks and runtime credentials. Bind host
forwards to loopback and keep provisioning networks inside Lima. Require an
explicit TCG choice when nested KVM is unavailable. Report measured results
without presenting starting budgets as minima.

## Completed

- [x] Implement host lifecycle, immutable settings, resource preflight and
  bounded guest-command delegation.
- [x] Install stable/2026.2 services on ARM64 with source/image provenance,
  persistent state and restart dependency fixes.
- [x] Seed flavors and traits safely; implement whole-node allocation,
  matching, impossible-request, exhaustion and cleanup checks.
- [x] Validate fake installation and service/scheduling acceptance at 8 GiB.
- [x] Validate fake runtime service/scheduling and retained-resource persistence
  at 6 GiB. Corrected reboot passes without manual service restarts.
- [x] Install VM mode with a 40 GiB sparse outer disk and 5 GiB Cinder pool;
  prove actual nested KVM, Glance checksum roundtrip, Cinder lifecycle and
  Horizon admin login.
- [x] Pass all four unassisted baseline boots at 4096 MiB per backing node:
  A100 and H100, twice each, including IPA/image-write evidence, SSH, matching
  Nova metadata, outbound access and cleanup.
- [x] Pass one complete 4096 MiB A100 boot using optional HTTP IPA transfer,
  with the same locked IPA artifact, GRUB PXE boot and full acceptance checks.
- [x] Validate VM exhaustion for both GPU profiles and impossible-trait requests:
  `ERROR` / `NoValidHost`, no allocation, and owned-resource cleanup.
- [x] Pass the gated 3072 MiB repeat trial: both profiles twice, four boots total.
- [x] Record healthy 2048 MiB IPA initramfs failure on both nodes and retain
  3072 MiB for the locked image/configuration; skip smaller sizes.
- [x] Pass all 92 host-side tests and shell syntax checks after final review.
- [x] Fix resume to enumerate installed DevStack unit files, including unloaded
  inactive services omitted by the earlier unit glob.
- [x] Replace stop-propagating `Requires` dependencies with `Wants` plus `After`;
  a live MySQL restart preserved active Keystone/Ironic/Nova services, token
  issuance and all four Neutron agents.

- [x] Pass live persistence helper across a 12 GiB outer-VM restart: original
  guest-disk marker, server/node association, whole allocation, Glance checksum
  and Cinder volume retained. Seven local helper tests also pass.
- [x] Pass 12 GiB Horizon, Neutron, Glance and Cinder checks with no failed units.

## Final acceptance completed

- [x] Pass four serial real deployments at 12 GiB outer RAM and 3072 MiB
  per backing node, two cycles each for A100 and H100.
- [x] Pass exhausted A100/H100 and impossible-trait requests with NoValidHost,
  zero allocations and owned-resource cleanup.
- [x] Observe 720 memory samples with zero OOM kills and no swap counter growth.
- [x] Pass bounded 256 MiB Glance SHA-256 roundtrip and 1 GiB unattached Cinder
  lifecycle; clean all test resources and temporary payloads.
- [x] Sync final reviewed helpers and resume successfully; verify no Nova
  servers, both nodes available and powered off, all four Neutron agents
  healthy, and zero failed systemd units.

M1/M2 TCG execution, smaller fresh-install RAM budgets, concurrent deployment
capacity and Cinder attachment/block I/O remain outside the tested scope.
Storage checks establish bounded growth, not maximum capacity.

## Current validated profile and evidence

Fresh fake installations retain 8 GiB RAM because installation was tested at
that budget. The existing fake installation runs at its saved 6 GiB setting:
service, scheduling, resource persistence and corrected restart checks pass.
A fake server can reconcile to `SHUTOFF` because `FakeDeploy.deploy` never
powers on the node; `server start` restores `ACTIVE` without changing the
persisted node association or allocation. This is not lost driver state.

Fresh disks are 40 GiB sparse with a 5 GiB Cinder pool. Existing fake storage
remains 80 GiB / 20 GiB. On December 6 (UTC), guest root used approximately
13 GiB after storage-test cleanup; the host Lima disk occupied approximately
14 GiB and host free space was 91 GiB. These are snapshots, not minimum disk
requirements.

The completed four-boot baseline is logged at `/tmp/ironic-vm-boot-4g.log`,
with evidence `20261111T195029Z-ac726f` in guest acceptance state. The command
exited successfully. Horizon evidence is `20261111T193709Z-543fbf`.
The optional HTTP IPA A100 diagnostic passed, logged separately at
`/tmp/ironic-vm-http-4g.log` with evidence `20261112T013514Z-838e89`.
HTTP took approximately 12 minutes versus approximately 7 minutes for TFTP,
so the exact configuration was rolled back and the conductor restarted on
TFTP. HTTP remains optional and tested, with no measured speed advantage.
The initial 3072 MiB HTTP trial was interrupted cleanly before a RAM result;
both nodes returned to `available`, and this is not a RAM failure.

The first 3072 MiB TFTP trial passed two A100 boots and one H100 boot. The
immediate H100 redeployment failed before boot with Placement reporting no
candidates and Nova returning `NoValidHost`; this is not a RAM failure.
Positive requests now have a 180-second Placement readiness gate and save
`placement-before-create.json`. The gated rerun passed all four boots: both
profiles completed two cycles and exited zero. Evidence is
`/opt/stack/lab-state/trial-3072-fbf758bf-result.json`, including
`negative_requests: true`. The root `lab-memory-3g` sampler records
`memory-vm-backing-3g.log`. The first 2048 MiB attempt was blocked before boot
by a missing metadata-agent heartbeat and restored 3072 MiB, leaving its RAM
result inconclusive. The healthy retry failed on both nodes during IPA
initramfs unpacking, followed by a root-filesystem kernel panic. Evidence is
`/opt/stack/lab-state/sizing-2048-1794576909/node-{0,1}-console.log`.
This is not proven OOM. SIGINT allowed owned-resource cleanup and restoration
to 3072 MiB. Negative GPU checks passed; 1024 and 512 MiB were not attempted.
Retain 3072 MiB for this locked IPA and boot configuration, without claiming
a universal minimum. The 12 GiB outer-VM restart/persistence proof passed,
recorded in `persistence-check-12g.log` and `persistence-check.json`. Saved
outer memory is 12 GiB; backing-node and `local.conf` memory are 3072 MiB.
The final corrected four-boot run passed on December 5 (UTC), with acceptance
evidence `20261205T032107Z-a62ff7` and host log
`/tmp/ironic-vm-acceptance-tftp-dec05.log`. Resume restores the TFTP conntrack
modules and router helper rule required after reboot. December 6 final helper
sync/resume and bounded storage checks also passed. Full evidence and limits
are recorded in [validation](../../validation.md).

At 12 GiB, Horizon login (`20261113T141535Z-2844c9`), Neutron agents/router/
outbound-route checks (`20261113T141537Z-9f45e3`), Glance checksum and Cinder
1 GiB lifecycle passed. Standalone `tftpd-hpa` conflicted with xinetd port 69
after boot; it is disabled only after checking xinetd's enabled TFTP config.
Failed state was reset and no units remain failed.

An unattended MySQL upgrade on November 13 stopped OpenStack services through
the original `Requires=mysql` dependency; the database restart did not restart
the APIs. The revised `Wants`/`After` rule passed a live MySQL restart without
stopping the checked services.

The baseline uses one NIC per backing node, ARM serial console
`ttyAMA0,115200`, native ARM64 GRUB PXE and non-loopback upstream DHCP DNS.
The locked master ARM64 IPA artifact passed with the stable Ironic conductor.
Dnsmasq uses shallow HTTPS tag `v2.91rc5`, recorded commit
`5990074ab0d125e84f8f48a94cee57abe5e54f7d`, with retry binary-version checks.
See [the validation record](../../validation.md) for findings and evidence.

## Execution rulings

Implementation is authorized by “ok, lets build it”; the user explicitly
allowed subagents. Work began in an unborn repository and proceeds in place
on `codex/ironic-lima` so collaborators share the user-visible workspace.
