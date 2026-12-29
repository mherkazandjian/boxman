# talos-unattended

A seven-VM Talos Linux lab that installs without a console, a browser or an
interactive prompt: three control planes, three workers and one Ubuntu
control VM. Boxman creates the VMs; the Talos side is configured through the
Talos API from the control VM.

> **Status: work in progress.** A plain `boxman up` takes the lab from
> nothing to a healthy cluster and can be rerun safely: conf.yml runs the
> preflight as its `pre_up` hook and the install driver as its `post_up`
> hook (doc/hooks.md). `make install` is the same `boxman up`. Flux is
> opt-in. The default 3+3 profile has **not been verified on a real host
> yet**; try `TALOS_PROFILE=smoke` first.

## Topology

| VM | group | vCPU | RAM | boot disk | address |
| --- | --- | ---: | ---: | ---: | --- |
| control | management | 2 | 2 GiB | 40 GiB | DHCP (dynamic range) |
| cp-01..cp-03 | talos | 2 | 4 GiB | 50 GiB | `<prefix>.11`-`.13` (reserved) |
| worker-01..worker-03 | talos | 4 | 6 GiB | 150 GiB | `<prefix>.21`-`.23` (reserved) |
| Kubernetes API VIP | - | - | - | - | `<prefix>.5` |

Total: 20 vCPU, 32 GiB RAM, 640 GiB of (thin) boot disks, plus headroom for
building the template.

`TALOS_PROFILE=smoke` renders the 1+1 smoke profile instead: `control`,
`cp-01` and `worker-01`, sized as above (8 vCPU, 12 GiB RAM, 240 GiB). Pick
the profile before `boxman up`; the default, `full`, is the table above.

- **management** owns the `fabric` NAT network. Its DHCP reservations map
  every Talos node's pinned MAC to its address and hostname, so a node's role
  never depends on boot or discovery order.
- **talos** holds six ISO-boot VMs on `management::fabric`. Their empty
  disks fall through to the shared Talos metal ISO (`isos.talos-install`),
  and they wait in maintenance mode until a config is applied.
- **templates.control-base** is a non-secret Ubuntu recipe: the operator's
  public key, the guest agent and pinned `talosctl`, `kubectl` and `flux`,
  each checked against its sha256. One fail-fast script installs the tools
  and writes the readiness marker as its last step, so a failed download or
  checksum fails the template build instead of publishing it.

The Talos guests have no ssh by design: `boxman ssh` does **not** reach them,
and no ssh or Ansible task may target the `talos` group. Only the control VM
is reached over ssh (`boxman ssh management_control`), with the operator key
the template authorizes. The `management` group deliberately has no
`admin_pass`, so boxman injects no key and no password exists.

## Inputs

Everything site-specific is private and comes from the environment:

```sh
cp inputs.env.example inputs.env && chmod 600 inputs.env
$EDITOR inputs.env           # replace every PLACEHOLDER
set -a; . ./inputs.env; set +a
```

`inputs.env` is git-ignored. With nothing supplied, `conf.yml` still renders
(for the repository's checks), and `gen-config.sh` refuses any value still
containing `PLACEHOLDER`.

## Version set

`versions.env` pins the tested set; its comments record where each value
and hash came from. `conf.yml` and `gen-config.sh` both read it, so nothing
version-related goes in `inputs.env`.

| pin | value | source |
| --- | --- | --- |
| Talos | v1.14.5 | latest stable release |
| `talosctl` | sha256 `ff432b68…` | the release's `sha256sum.txt` |
| Image Factory schematic | `ce4c9805…` | `siderolabs/qemu-guest-agent` only |
| boot ISO | the release's `metal-amd64.iso`, sha256 `1505108d…` | the release's `sha256sum.txt` |
| installer image | `factory.talos.dev/metal-installer/<schematic>:v1.14.5@sha256:8a510984…` | the factory registry's digest for the tag |
| Kubernetes | 1.37.1 | Talos v1.14.5's default; 1.14 supports 1.33-1.37 |
| `kubectl` | v1.37.1, sha256 `65691ff7…` | `dl.k8s.io` `.sha256` |
| `flux` | v2.10.0, sha256 `208dd701…` | the release's checksums file; supports Kubernetes 1.35-1.37 |

The boot ISO is the release's own, not the Image Factory ISO of the
schematic: the factory regenerates that asset from time to time with a new
FAT volume serial, so a pinned hash of it goes stale. The boot ISO only runs
maintenance mode; the installed system gets the guest agent extension from
the installer image, which is built from the schematic and pinned by digest.

The file is plain `KEY=value` lines (no quotes or expansion). An
environment variable of the same name overrides a pin, and `gen-config.sh`
logs each override. To move to a new set, change every related pin together
(the ISO and installer image embed the Talos version, the installer image
also the schematic id, and
`tests/test_talos_unattended_box.py` checks that they agree), record the
sources in the comments, then repeat the real-`talosctl` checks described in
[Testing](#testing).

## Installing

```sh
cp inputs.env.example inputs.env && chmod 600 inputs.env   # fill it in
set -a; . ./inputs.env; set +a
boxman up           # preflight, the VMs, then configure, bootstrap and check
make status         # read-only report
```

`make install` (`scripts/install.sh`) is the same `boxman up`, with an
inputs file of your choice (`make install INPUTS=...`); `make preflight`
runs the checks alone and changes nothing. Plain `boxman up` does not source
`inputs.env` or `TALOS_INPUTS`: export the inputs first, as above. Hooks use
those same values and `BOXMAN_CONF_FILE`; a stale inputs file beside the box
cannot silently redirect the preflight or driver to another lab.

Use the **local** runtime. Hooks run on the host even when boxman selected
Docker, and this box rejects a non-local `BOXMAN_RUNTIME` before querying
host libvirt. The CLI may already have prepared its Docker runtime before
the hook runs; select `--runtime local` explicitly if necessary. Host tools:
`virsh`, `ssh`, `ssh-keygen`, `tar`, `flock`, `sha256sum`, `awk`, `df`, `ip`,
and Python with boxman importable. With the default
`TALOS_LIBVIRT_USE_SUDO=true` the driver runs `sudo -n virsh`, so your user
needs passwordless sudo for `virsh`; boxman itself runs more than `virsh`
through sudo to create the VMs. A user in the `libvirt` group, who reaches
`qemu:///system` without sudo, sets it to `false`. Each project uses its own
`<project>-control-base` template.

`boxman up` runs `scripts/install.sh --pre-up` first, which is
`scripts/preflight.sh`: if it fails, project provisioning has not started. After boxman
created or started the VMs, it writes a record of the domains and network
it created (including unconsumed receipts from an interrupted post-hook) and runs `scripts/install.sh --post-up`, the serial
install driver. The driver stops at the first failed stage with a message
naming it, and `boxman up` exits non-zero; fix the cause and run `boxman up`
again. A rerun checks what the earlier run built and changes nothing that
is already right: it never regenerates the cluster identity, re-sends a
node's initial config or bootstraps etcd a second time. `boxman up --force`
is refused by the pre_up hook: on a partly provisioned project it would
deprovision and provision the VMs again while the cluster identity lives on
in the backup, and this box never needs it. Two `boxman up` runs of the
project by the same user never overlap: boxman holds a per-user project
lock from the first hook until the last hook and child cleanup finish.
See [the hook contract](../../doc/hooks.md) for signal handling and limits.

| stage | what it does, and what it refuses |
| --- | --- |
| preflight | `scripts/preflight.sh`, before project provisioning: inputs and pins, libvirt with the local runtime, exactly one control VM and 3+3 nodes (or 1+1 with `TALOS_PROFILE=smoke`), memory and disk for what is not yet running or created, the fabric subnet against every other libvirt network, host address and route, the operator key, the backup location, and Flux's inputs when it is on. Every reading is checked; a failed or partial one stops the run. A domain or network of the project may exist only with this driver's UUID record or a complete pending receipt from a successful boxman up: a first run, or one after an `up` that never finished, refuses any that exist (matching names prove nothing); a later run finds exactly the domains and network it recorded, by UUID. `TALOS_INSTALL_DISK` must be `/dev/vda`, the one boot disk boxman creates |
| up, ownership | boxman's own `up`. The driver then reads boxman's record of that run (`BOXMAN_UP_RECORD`, checked against `BOXMAN_UP_RUN_ID`): on a first run every VM and the network need a creation receipt. All handed UUIDs are persisted as `created=pending` before libvirt verification; successful verification promotes the record to `created=yes`. A query failure can be retried using those UUIDs. On later runs, unchanged unconsumed receipts are accepted, but new or replaced resources are refused. A disk allocation first observed on recovery is never treated as proof the disk stayed empty; the maintenance API must prove it empty. A partly recreated project, a record of another run, or a failed `up` stops it |
| control | `scripts/control-exec.sh verify`: the control domain's UUID, its one lease on the fabric, and its ssh host key read from inside the guest through the libvirt guest agent. ssh then uses only the operator key, `BatchMode` and that pinned host key, nothing from `~/.ssh/config`. The control VM's `talosctl`, `kubectl` and `flux` must be the pinned versions |
| nodes | per Talos node, from libvirt: one NIC on this project's fabric with the reserved MAC, exactly one disk (`vda`, the recorded one, in the workspace, of the declared size), and a DHCP lease for the MAC that is the reserved address. A disk with no byte allocated since its creation was recorded counts as evidence it is still empty |
| ship | the control-side scripts, `versions.env`, the node and disk tables and the control-side inputs (never a credential) to `~/talos-unattended` on the control VM |
| restore, generate | `gen-config.sh --dry-run` first, so its checks on `TALOS_STATE_DIR` (no checkout, physical path) run before anything is written there; a control VM that lost its state gets it back from the backup; then `gen-config.sh` (identity created once). A journal entry the backup holds but the control VM lost stops the run |
| apply | `scripts/apply-config.sh` on the control VM: a fresh node must answer the maintenance API and not the authenticated one; exactly one link's `permanent_addr` must be its reserved MAC, and the install disk must be the node's only writable disk, of the declared size, and positively empty: the maintenance API's volume listing names it with nothing on it, or, when Talos does not list volumes in maintenance mode, the host saw nothing written to it since boxman created it. The config goes out once, under a journal, and the node must come back on the authenticated API. A recorded node is only ever reached authenticated: no answer is an error, never a reason to retry insecurely, and a changed config is drift (v0 does not update installed nodes) |
| bootstrap | `scripts/bootstrap.sh`: etcd is bootstrapped once, on the first control plane's own address (never the VIP), under the state lock and a journal. An unconfirmed earlier request is inspected, never repeated; an existing etcd is never bootstrapped; a missing journal alone never authorizes a bootstrap: every control plane must show etcd waiting for it (service state `Preparing`, no members and an empty etcd data directory, read with `talosctl list`) several times in a row. An unreadable, empty or malformed journal entry stops the run, every journal write is checked, and a backup never drops an entry the control VM lost. Then: one etcd member per control plane, a kubeconfig, every node Ready, CoreDNS and the CNI rolled out, and a test Deployment (`talos-smoke/smoke`) Running |
| flux | `scripts/flux.sh`, only with `TALOS_FLUX=on` (below) |
| status | `scripts/status.sh` on the control VM |

After every stage that changes it, the control VM's state is copied to
`TALOS_BACKUP_DIR/state` (0700): the secrets bundle, talosconfig, configs,
the journal and the kubeconfig. Its fingerprint must never change. The
backup's physical path must lie outside the workspace and outside any git
checkout. The driver keeps its own record, the pinned host key and a copy
of the kubeconfig (0600) in `<workspace>/driver`. A run stopped while it
swapped a new backup in can leave only `state.old`, the backup before it. The
next run puts that one back first, and then takes a new backup from the
control VM.
Pending VM ownership is not a recorded cluster identity: both preflight and
the post-hook refuse an existing backup identity when the driver has none
recorded, including a backup supplied through changed inputs.

Boxman retains unconsumed UUID receipts in its user cache until every
post-hook succeeds; a failed workspace record write or failure before this
driver starts can therefore be retried. A persistent inventory failure that
prevents boxman ever observing a UUID cannot establish ownership: inspect
and recover that project explicitly. A failed up body is also not a valid
Talos install handoff. A failed retry keeps an unchanged receipt from an
earlier successful up. If any creation receipt was carried, late disk
allocation readings cannot supply creation-time empty-disk evidence; the
maintenance API must prove the disk empty. Never adopt resources merely
because names match.

`boxman up` and `make install` exit **2** for a failed hook. The message
includes the hook's underlying status: **1** for a failed stage, **3** for
drift needing a person (a recreated VM, changed installed config,
unconfirmed etcd bootstrap, or changed identity). Direct driver stage
commands retain those statuses. A converged run exits **0**.

Waits are bounded, in seconds: `TALOS_CONTROL_TIMEOUT` (900, control VM
verified), `TALOS_LEASE_TIMEOUT` (600, node leases), `TALOS_MAINTENANCE_TIMEOUT`
(600), `TALOS_INSTALL_TIMEOUT` (1200), `TALOS_AUTH_TIMEOUT` (300),
`TALOS_ETCD_TIMEOUT` (600), `TALOS_KUBE_TIMEOUT` (900), `TALOS_FLUX_TIMEOUT`
(600). `TALOS_SMOKE_IMAGE` (the `pause:3.10` image-index digest in `versions.env`) and
`TALOS_CNI_DAEMONSET` (default `kube-flannel`) name the test workload's image
and the CNI to wait for. Every `talosctl` and `kubectl` call is killed after
`TALOS_CALL_TIMEOUT` (60 s), and `kubectl` requests time out after
`TALOS_REQUEST_TIMEOUT` (30 s), so a hung request cannot outlive its stage.

### Flux (opt-in)

Flux is off unless `TALOS_FLUX=on`. Then preflight requires `GITLAB_HOST`,
`GITLAB_OWNER`, `GITOPS_REPOSITORY`, `GITOPS_BRANCH`, `GITOPS_CLUSTER_PATH`
(relative, inside the repository) and `GITLAB_TOKEN`, before anything is
created. Before a first bootstrap, `flux.sh` reads the destination through
the GitLab API: the project and the branch must exist (`flux bootstrap`
would create them, v0 never does), and the cluster path on that branch must
be new, unless this cluster's journal records its own interrupted bootstrap
to exactly that target. An occupied or unreadable destination stops the run.
Whether Flux is already installed is read with `--ignore-not-found`; a read
that fails is never taken for absence. An interrupted bootstrap of this
cluster is resumed, also when it got as far as the `flux-system`
Kustomization, which flux creates before the GitRepository. A Kustomization
removed later is not put back unasked: the run stops and says how to
bootstrap again. It bootstraps with `--deploy-token-auth`, so Flux keeps only a
read-only deploy token. The token travels to the control VM on stdin and
reaches `flux` and `curl` through the environment and stdin, never argv, a
file or the log. A rerun leaves an existing bootstrap alone if it points at
the same repository, branch and path, and stops as drift if not. Either way
the root GitRepository and Kustomization must be Ready.

## Generating machine configs

`scripts/nodes-from-conf.py` prints the node table from `conf.yml` (on the
host, where boxman is installed); `scripts/gen-config.sh` turns it into
configs on the control VM:

```sh
python3 scripts/nodes-from-conf.py > nodes.txt
scripts/gen-config.sh --inputs inputs.env --nodes nodes.txt --dry-run   # the plan only
scripts/gen-config.sh --inputs inputs.env --nodes nodes.txt
```

The pins come from `versions.env` beside `scripts/` unless `--versions FILE`
names another file. Render the node table with the same `TALOS_PROFILE` as
the VMs. For the smoke profile:

```sh
TALOS_PROFILE=smoke python3 scripts/nodes-from-conf.py > nodes.txt   # cp-01, worker-01
scripts/gen-config.sh --inputs inputs.env --nodes nodes.txt --dry-run
```

`gen-config.sh` validates every input and the node table (3+3, or the 1+1
smoke profile) before it does anything. That includes CIDRs Talos would
reject later (host bits set) and ones that overlap each other, the VIP or a
node address. Then it:

1. checks that `talosctl` is exactly `TALOS_VERSION`, and that `python3`
   with PyYAML (part of the control template) is there to check configs;
2. refuses a `TALOS_STATE_DIR` that is, or might be, inside a git checkout,
   before creating anything. The path may not contain `.` or `..`, and its
   nearest existing directory is resolved through any symlinks first. Every
   parent of that physical path must be searchable and must not hold a
   checkout's `.git` (a worktree or submodule's `.git` file, or a `.git`
   directory with a `HEAD`). When git is installed, it must also positively
   answer "not a git repository". Anything uncertain (an unresolvable path,
   an unreadable `.git` or parent directory, or a git error such as dubious
   ownership) is a refusal. Once created, the directory must still resolve
   to the checked physical path, the only one used from then on. It is then
   locked (0700);
3. creates the secrets bundle **once** (`talosctl gen secrets`), and only in
   an empty state directory. It records the bundle's fingerprint and identity
   inputs, and every rerun reuses it. A missing, altered or mismatched
   bundle, or a changed cluster name, endpoint or version, stops the run.
   So does a missing bundle beside any earlier state (identity, talosconfig,
   configs or patches): it never mints a second cluster identity;
4. runs `talosctl gen config` with explicit Talos and Kubernetes versions,
   install disk and installer image. A cluster patch sets the NTP servers
   (a `TimeSyncConfig` document) and the pod/service CIDRs (the
   `KubeNetworkConfig` document);
5. patches each node: first the optional patches from `TALOS_PATCH_DIR`
   (`all.yaml`, `<role>.yaml`, `<node>.yaml`), then the generated node patch.
   That patch holds four Talos v1.12+ documents: a `HostnameConfig` with the
   node's static name, a `LinkAliasConfig` that names the NIC with the
   node's reserved MAC `fabric`, a `DHCPv4Config` on `fabric` and, on control
   planes only, a `Layer2VIPConfig` for the shared VIP on `fabric`.
   `scripts/check-node-config.py` then compares the merged config with the
   generated one, document by document. A patch may change other documents,
   but it may not add or delete one. It also may not change:
   - cluster identity and trust: the `DiscoveryIdentityConfig`,
     `KubeClusterConfig`, Kubernetes and aggregator CA, service account,
     etcd encryption, authentication and authorizer documents, and the
     main document's type, tokens and CAs;
   - install inputs: the `UnattendedInstallConfig` (installer image and
     disk);
   - networking: the `KubeNetworkConfig` (the CIDRs) and the node patch's
     documents;
   - the legacy v1alpha1 fields (`machine.network`, `machine.install`,
     `cluster.network`, ...) that would duplicate these documents.

   The checker also confirms the node's name, MAC, DHCP and VIP-by-role
   independently of the patch. Every config is then validated
   (`--mode metal --strict`). A rejected or invalid config stops the run
   with nothing published, and the error names only the setting, never its
   value;
6. writes a `talosconfig` whose endpoints are the control-plane addresses,
   never the VIP, once only. It publishes configs only after all of them
   pass and reports each node as `created`, `changed` or `unchanged`.

`patches.example/` shows one patch at each level: `all.yaml` bounds the
boot-time wait for NTP, `controlplane.yaml` adds an API certificate name,
`worker.yaml` labels the workers and `worker-01.yaml` adds a zone label to
one node. Copy the directory, adapt it and point `TALOS_PATCH_DIR` at the
copy. A patch for one role must only touch documents that role's config
has (the API server's exists only on control planes), or the check rejects
it as an added document.

Only commands and file paths are logged; no secret is printed. Back up
`TALOS_STATE_DIR` off the control VM: losing the secrets bundle means losing
the ability to manage the cluster.

## Testing

`pytest tests/test_talos_unattended_box.py` needs no VMs and no network: it
renders `conf.yml` and runs the scripts against a fake `talosctl` on `PATH`.
The fake writes the v1.14 document layout and merges the way `talosctl`
does: lists append, maps merge, and `$patch: delete` removes a document.

`pytest tests/test_talos_unattended_driver.py` keeps four driver contract checks
in the default tier (fresh install, rerun, drift and plain up).
`pytest -m slow tests/test_talos_unattended_driver.py` runs the remaining
failure/recovery matrix. CI runs that matrix when the box, its tests or
boxman's own code changes. Both selections run the install driver
and every stage script unchanged against fake `virsh`, `ip`, `df`, `boxman`,
`ssh`, `talosctl`, `kubectl`, `flux` and `curl` (tests/fakes/talos_unattended.py)
sharing one simulated lab: a fresh install, a converged rerun, and a failure
and a resume for every stage.

Point `TALOS_UNATTENDED_TALOSCTL` at a `talosctl` of the pinned release to
also run the same checks against the real binary. It needs no cluster and no
network. With it, the tests check that:
- every config passes `validate --strict`;
- the patch forms land as expected;
- every protected change is caught after Talos' own merge;
- a rerun is byte-identical;
- the fake writes exactly the real document layout.

```sh
curl -fsSLo talosctl https://github.com/siderolabs/talos/releases/download/v1.14.5/talosctl-linux-amd64
echo "<TALOSCTL_SHA256 from versions.env>  talosctl" | sha256sum -c - && chmod +x talosctl
TALOS_UNATTENDED_TALOSCTL=$PWD/talosctl pytest tests/test_talos_unattended_box.py
```

## Known limitations

- Whether `link.permanent_addr` carries the libvirt MAC on the virtio NIC
  is checked by `apply-config.sh` on every fresh node before its config is
  sent: a node where it does not stops the run.
- v0 does not update an installed node, replace one, or change the profile
  of a built lab: those stop as drift.
- The hooks run with boxman's environment and call `python3` (or
  `TALOS_PYTHON`) for `scripts/box-facts.py` and `nodes-from-conf.py`, which
  import boxman: that interpreter must have boxman installed.
- Use a dedicated key for `TALOS_OPERATOR_KEY`. boxman treats the
  management group's `admin_key_name` as its own: `boxman deprovision
  --cleanup` deletes that key, and boxman generates a new one there if it is
  missing (which the control template would not authorize).
- The Talos ISO stays attached after installation. The firmware boots the
  disk first (`hd,cdrom`), so an installed node does not boot the ISO again.
- Patches may change existing documents only. Adding a config document (for
  example an extension service or a trusted root) or deleting one is
  rejected for now.
- A single hypervisor is a single failure domain. Three control-plane VMs do
  not make the lab highly available.
- Delivery is through the Talos maintenance API, which is unauthenticated
  before a node is configured: keep `fabric` dedicated to this lab.
