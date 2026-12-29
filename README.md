# boxman

Boxman (**box** **man**ager) is a package that can be used to manage infrastructure using
configuration files (yaml). It is inspired by ``Docker Compose`` and ``vagrant``.
The main goal is to avoid having many dependencies and to keep it simple and customizable.


## Features

- Declarative VM provisioning via YAML configuration
- Supports libvirt/KVM with QEMU
- Network and disk management
- **Networking**: per-cluster libvirt networks (`nat`, `route`, `bridge`, and an address-free `isolated` for labs), host bridges for hybrid labs via `shared_networks`, automatic reconciliation of network changes on `up`/`update`, and self-healing host isolation for routed networks — see [Networking](doc/network.md)
- Snapshot support
- Cloud-init integration
- **Cloud-init template creation**: build template VMs from cloud images with inline cloud-init config
- **Auto-creation of templates on provision**: if a cluster's `base_image` references a template defined in the `templates` section and the template VM does not yet exist, it is automatically created before provisioning proceeds
- **Image caching**: downloaded cloud base images are stored in a local cache directory so the same image is only downloaded once across multiple projects
- **Image import**: define a libvirt VM from a pre-built `(disk + XML)` package described by a JSON manifest, served from disk or over HTTP/HTTPS — see [Image Management](doc/image-management.md)
- **OCI registry images** (via `oras`): publish qcow2 disks + optional `vmimage.json` metadata with `boxman image push`, inspect a reference with `boxman image inspect`, and use an OCI image as a base via a template `image.uri: oci://…` or directly with `base_image: oci://…`. Both boxman's own titled-qcow2 artifacts and KubeVirt **containerDisk** images (qcow2 embedded at `/disk/`, e.g. `oci://quay.io/containerdisks/ubuntu:24.04`) are supported — see [Image Management](doc/image-management.md)
- **Runtime environments**: execute provider commands locally or inside a Docker container
- **Per-cluster providers**: a project can mix `libvirt` VM clusters and `docker-compose` container clusters, with every verb (`up`, `ps`, `snapshot`, `control`, ansible inventory) working across both — and VM↔container L2 adjacency over a shared bridge. See [Providers](#providers)
- **`boxman up`**: idempotent bring-up command — provisions if no infrastructure exists, starts/resumes VMs if they are powered off or paused
- **`boxman update`**: incrementally apply config changes to a running project — add/remove VMs, adjust CPU/memory, grow and detach disks; changes that need a guest restart are deferred unless `--restart` is given
- **Windows guests (experimental)**: an unattended Windows Server install through the ISO-boot path, reachable over WinRM and OpenSSH — findings, gaps and design in [Windows guests](doc/windows-guests.md), proof of concept in [`boxes/windows-server-2022-iso-boot`](boxes/windows-server-2022-iso-boot)
- **`up` hooks**: `hooks: {pre_up: [...], post_up: [...]}` runs named tasks before project provisioning and after it succeeded (Docker runtime preparation happens earlier), handing the `post_up` tasks a record of the domains and networks that `up` created — see [`doc/hooks.md`](doc/hooks.md)
- **Talos Linux lab (work in progress)**: three control planes, three workers (or a 1+1 smoke profile) and an Ubuntu control VM; a plain `boxman up` installs the cluster unattended through its hooks (preflight, then config delivery, a once-only etcd bootstrap and health checks), with Flux opt-in — see [`boxes/talos-unattended`](boxes/talos-unattended)
- **Disk reclaim and storage hygiene**: `boxman storage` inspects qcow2 footprint, runs guest-side fstrim, compacts qcow2 files, and compresses snapshot memory dumps with zstd — see [Disk Reclaim and Storage](doc/storage.md)

## Quick Start

### Native (Host) Installation

```bash
pip install .
```

For docker-compose clusters, also install the optional extra (provides the
Docker SDK needed by Ansible's `community.docker` connection plugin):

```bash
pip install '.[docker-compose]'
```

### Docker-based Libvirt Environment

Boxman includes a containerized libvirt/KVM environment for development and testing without
modifying your host system. Only requires Docker with compose v2 and `/dev/kvm` on the host.
Boxman brings the container up automatically — no manual `docker compose up` needed.

```bash
# Minimal end-to-end flow for a brand new machine
cd boxes/tiny-libvirt-ubuntu-24.04-cloudinit-docker-runtime
boxman --runtime=docker up          # provision VMs inside the docker runtime
boxman --runtime=docker destroy -y  # tear down everything, no prompt
```

What happens on first `up`:

- The libvirt container image is built (`docker compose up -d --build`) and
  started. Per-project host ports are derived from the project name so
  multiple boxman projects on the same host do not collide on `2222 / 16509 / 16514`.
- `workspace.path`, every cluster `workdir`, and the template `workdir`
  are bind-mounted into the container at the same absolute path, so
  `virsh`, `qemu-img`, and `rsync` inside the container see the same
  file layout as the host.
- Each workdir is tagged with a `.boxman-runtime` sentinel recording
  which runtime owns it. Running `boxman --runtime=docker up` against a
  workdir that was previously used with `--runtime=local` (or vice
  versa) triggers an interactive prompt suggesting a runtime-specific
  alternative path (e.g. `~/workspaces/myproj-docker-runtime`).
- In `conf.yml`, set `provider.libvirt.use_sudo: False` for the docker
  runtime — the container already executes libvirt commands as root via
  `docker exec --user root`.

**SSH access to VMs**: under the docker runtime, VM IPs live on libvirt's
internal NAT network, which only exists inside the container. The
generated `ssh_config` therefore includes a `Host boxman-libvirt-jump`
stanza and a `ProxyJump boxman-libvirt-jump` directive on every VM
entry, so host-side `ssh`, `scp`, and ansible transparently hop through
the container. The jump stanza uses the container's auto-generated
`qemu_user` key (bind-mounted at `.boxman/runtime/docker/data/ssh/id_ed25519`)
and a per-project SSH port so multiple boxman projects coexist without
collision. This works for clusters of any size — one jump host serves
every VM.

```bash
boxman --runtime=docker up
boxman --runtime=docker ssh           # gateway host
boxman --runtime=docker ssh boxman02  # any VM in the cluster
# equivalent direct form:
ssh -F <workspace.path>/ssh_config cluster_1_boxman02
```

To point a local `virt-manager` at the libvirt inside the docker runtime —
same host or a remote docker-runtime host — see
[Connecting virt-manager](containers/docker/README.md#connecting-virt-manager)
in the container README.

See [boxes/tiny-libvirt-ubuntu-24.04-cloudinit-docker-runtime/conf.yml](boxes/tiny-libvirt-ubuntu-24.04-cloudinit-docker-runtime/conf.yml)
for a ready-to-run example, and [containers/docker/README.md](containers/docker/README.md)
for the container internals.

### Create Template VMs from Cloud Images

Define templates in your `conf.yml` with inline cloud-init configuration:

```yaml
templates:
  my_ubuntu_template:
    name: ubuntu-24.04-base-template
    image: file:///path/to/ubuntu-24.04-server-cloudimg-amd64.img
    os_variant: ubuntu24.04
    memory: 2048
    vcpus: 2
    # Resize the cloud image disk to the given size (requires qemu-img).
    # The guest filesystem is grown automatically by cloud-init's growpart module.
    disk_size: 20G
    # Connect to a bridge device directly (recommended for internet access).
    # If omitted, boxman auto-resolves the bridge from the 'network' name.
    bridge: virbr0
    # The libvirt network name (used to auto-resolve bridge if 'bridge' not set)
    network: default
    cloudinit: |
      #cloud-config
      hostname: my-template
      manage_etc_hosts: true
      ssh_pwauth: true
      chpasswd:
        expire: false
        users:
          - name: ubuntu
            password: ubuntu
      package_update: true
    # Optional: custom network config for cloud-init (default: DHCP via virtio)
    # cloudinit_network_config: |
    #   version: 2
    #   ethernets:
    #     id0:
    #       match:
    #         driver: virtio
    #       dhcp4: true
```

```bash
# Create all templates defined in conf.yml
boxman create-templates

# Create specific templates
boxman create-templates --templates my_ubuntu_template

# Force re-creation of existing templates
boxman create-templates --force
```

> **Troubleshooting: Template VM has no IP address**
>
> - Ensure the libvirt network is active: `virsh net-list` — if `default` is
>   inactive, run `sudo virsh net-start default`.
> - Boxman will attempt to auto-start an inactive network, but the network
>   must already be *defined*.
> - Verify DHCP is working: `virsh net-dhcp-leases default`.
> - Check cloud-init logs inside the VM via `virt-manager` console or
>   `virsh console <vm-name>`.

### Image Caching

Boxman caches downloaded cloud base images so that the same image is only
fetched once, even when referenced from multiple projects. Caching is
configured globally in `~/.config/boxman/boxman.yml`:

```yaml
# ~/.config/boxman/boxman.yml
cache:
  enabled: true                        # set to false to disable caching
  cache_dir: ~/.cache/boxman/images    # directory where images are stored
```

Images are keyed by the filename component of their URL (e.g.
`ubuntu-24.04-server-cloudimg-amd64.img`). A cache hit skips the download
entirely; a cache miss downloads the file to `cache_dir` for future reuse.

#### Plain URL (no checksum)

```yaml
templates:
  ubuntu_base:
    image: https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-amd64.img
    # ...
```

#### URL with checksum verification

Supply the image as a dict with `uri` and `checksum` keys. The checksum
format is `algorithm:hexdigest` (any algorithm supported by Python's
`hashlib`, e.g. `sha256`, `md5`):

```yaml
templates:
  ubuntu_base:
    image:
      uri: https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-amd64.img
      checksum: sha256:a1b2c3d4e5f6...   # full hex digest
    # ...
```

Checksum verification behaviour:

| Situation | Behaviour |
|---|---|
| Cache hit, checksum specified | Verify cached file; **abort** on mismatch |
| Cache miss, checksum specified | Download, then verify; **abort** on mismatch |
| Cache hit, no checksum | Use cached file as-is |
| Cache miss, no checksum | Download and cache; no verification |
| Cache disabled | Download directly to working directory on each run |

> **Tip**: official Ubuntu cloud images ship a `SHA256SUMS` file alongside
> each image — use the hash from that file to ensure image integrity.

## Requirements

> **New here?** Run the guided prerequisites checker first — it verifies
> everything below and offers to install or fix anything that's missing:
> ```bash
> python3 scripts/installer/check_prerequisites.py
> ```

- Python 3.10+
- libvirt with KVM/QEMU (for local runtime)
- For Docker runtime: Docker with compose v2, `/dev/kvm` on the host
- For cloud-init templates: one of `cloud-image-utils`, `genisoimage`, `mkisofs`, or `xorrisofs`

## Installation

 - git clone
 - `pip install .` (or `pip install -e .` for development)
 - `pip install '.[docker-compose]'` adds the **Docker SDK for Python**.
   boxman never imports it — every docker call shells out to the `docker`
   CLI — but Ansible's `community.docker` connection plugin needs it on the
   control host to reach containers of a docker-compose cluster (`boxman
   run` / `tasks:`). Not required just to provision containers.
 - For the libvirt provider it is necessary that the user executing boxman
   can run sudo virsh and other libvirt commands (see below).
 - The boxman application config is searched at `~/.config/boxman/boxman.yml` by default.
   Use `--boxman-conf` to specify an alternative path.

### Other pre-requisites

    - sshpass
    - ansible

## Environment Variables in Config Files

Config files (`conf.yml`, `boxman.yml`) are rendered as Jinja2 templates before
being parsed as YAML. The following helper functions are available:

| Syntax | Description |
|---|---|
| `{{ env("VAR") }}` | Value of `$VAR`, empty string if unset |
| `{{ env("VAR", default="fallback") }}` | Value of `$VAR`, `"fallback"` if unset |
| `{{ env("VAR") \| default("fallback", true) }}` | Same, using Jinja2's built-in `default` filter |
| `{{ env_required("VAR") }}` | Value of `$VAR`, **error** if unset or empty |
| `{{ env_required("VAR", "custom error msg") }}` | Same, with a custom error message |
| `{{ env_is_set("VAR") }}` | `True` / `False` — useful in conditionals |

### Examples

```yaml
# conf.yml
clusters:
  my_cluster:
    admin_pass: {{ env_required("BOXMAN_ADMIN_PASS", "BOXMAN_ADMIN_PASS must be set") }}
    admin_user: {{ "admin" if env_is_set("BOXMAN_ADMIN_PASS") else "" }}
    optional_setting: {{ env("BOXMAN_OPTIONAL", default="default_value") }}
```

> **Legacy syntax**: The `${env:VAR}` format (resolved at runtime by
> `BoxmanManager.fetch_value()`) is still supported in `boxman.yml` fields
> like `ssh.authorized_keys` and `admin_pass`. The old `{{ env.VAR }}` dict
> access syntax has been renamed to `{{ environ.VAR }}` to avoid shadowing
> the `env()` helper function. The Jinja `{{ env("VAR") }}` syntax is
> preferred for new configurations as it supports defaults and conditionals.

## Runtime Environments

The `--runtime` flag (or `runtime:` in `boxman.yml`) controls *where* provider
commands are executed. The runtime is orthogonal to the provider:

| Runtime | Description |
|---|---|
| `local` (default) | Commands run directly on the host |
| `docker` | Commands run inside the boxman docker-compose container via `docker exec` |

```bash
# Local (default — same as omitting --runtime)
boxman provision

# Inside the boxman libvirt container
boxman --runtime=docker up

# Nuke everything set up under the docker runtime
boxman --runtime=docker destroy -y

# Set the default in ~/.config/boxman/boxman.yml:
#   runtime: docker
```

The bundled `docker-compose.yml` is shipped with the package. To use a custom
one, set `compose_file` in `runtime_config` or the `BOXMAN_COMPOSE_FILE`
environment variable.

**Cleaning up leftover state**: if a previous docker run left root-owned
files under `boxes/<name>/.boxman/` (libvirt runtime data), `make
boxes-clean` removes them via a throwaway `alpine` container. The same
fallback is used automatically by `destroy` and `destroy-runtime`.

## Providers

The **provider** controls *what* a cluster is made of. It is set per cluster,
so one project can mix them:

| Provider | Cluster contains | Declared with |
|---|---|---|
| `libvirt` (default) | KVM/QEMU virtual machines | `vms:` (or `boxes:`) |
| `docker-compose` | containers, one compose project per cluster | `boxes:` |

> **`docker-compose` means two different things in boxman.** As a *runtime*
> (above) it is where libvirt commands run — inside a container. As a
> *provider* (here) it is what a cluster is built from — containers instead of
> VMs. They are independent axes that happen to share a name. The
> docker-compose **provider** requires the `local` **runtime**, and says so
> explicitly if you mix them up.

```yaml
version: '2.0'                 # required to use per-cluster providers
project: shop

provider:
  docker-compose:
    project_name: shop

clusters:
  web:                         # containers
    provider: docker-compose
    workdir: ./.boxman/web
    boxes:
      cache:
        image: redis:7-alpine

  compute:                     # VMs, same project
    provider: libvirt
    base_image: ubuntu-24.04-minimal-base-template-cloudinit
    boxes:
      node01: { memory: 2048 }
```

Every verb works across both: `provision`, `up`/`down`, `ps`, `destroy`,
`snapshot`, `control`, and the ansible inventory. Two differences worth
knowing up front:

- **`boxman ssh` is VM-only.** Containers are reached with **`boxman exec
  <cluster>.<box>`**, which runs `docker compose exec` — no sshd sidecar and no
  keys baked into images.
- **`--cluster` scopes either provider; `--vms` is libvirt-only** and skips
  docker-compose clusters entirely, so `snapshot restore --vms node01` cannot
  quietly recreate your containers.

Container snapshots are `docker commit`-backed, and **named volumes are not
captured** — see the user guide for that caveat in full.

Start here:

- [`boxes/docker-compose-standalone`](boxes/docker-compose-standalone) — a pure
  container project: volumes, `exec`, inventory, snapshots. No KVM needed.
- [`boxes/hybrid-libvirt-docker-compose`](boxes/hybrid-libvirt-docker-compose) —
  a VM and a container sharing an L2 domain.
- [User guide](doc/docker-compose-provider/user-guide.md) ·
  [config schema](doc/docker-compose-provider/config-schema.md) ·
  [v1.0 → v2.0 migration](doc/docker-compose-provider/migration-v1-to-v2.md)

## Sample configuration

  See [`data/templates/boxman.yml`](data/templates/boxman.yml) and
  [`data/conf.yml`](https://github.com/mherkazandjian/boxman/blob/main/data/conf.yml)

## Usage

### Provision and manage VMs

````bash
export BOXMAN_ADMIN_PASS=$(cat ~/.onlyme/rocky-95-minimal-base-template-admin-pass)
boxman provision
boxman snapshot take --name "pre-upgrade" --compress-memory
# ... upgrade the kernel and then end up with a kernel panic
boxman snapshot restore --name "pre-upgrade"
````

The `--compress-memory` flag zstd-compresses the snapshot memory dump
(typically a ~71% reduction at sub-second/GB). Restore decompresses
transparently — no flag needed at revert time. The memory dumps go to
the cluster's `memory_snapshot_dir` when it sets one, else to its `workdir`;
the disk overlays to its `disk_snapshot_dir` when it sets one, else beside
their disks (a restore's are made beside the disks as they were when the
snapshot was taken). See
[Disk Reclaim and Storage](doc/storage.md) for the full reclaim
workflow and the `boxman storage` subcommand.

A VM that is shut off gets a disk-only snapshot: there is no memory to
save, `snapshot list` and `snapshot log` mark it `(disk only)`, and
restoring it leaves the VM shut off for `boxman up` to start. A paused VM's
snapshot saves its memory, and restoring it brings the VM back paused. A
VM that `boxman down` saved is refused, since a snapshot would not hold
its saved memory: run `boxman up` first.

### Output verbosity

By default boxman prints terse, docker-compose-style progress lines (the
important milestones only). Add `-v`/`-vv`/`-vvv` — either before or after the
sub-command — to reveal more detail, or `-q`/`--quiet` for warnings and errors
only:

```bash
boxman up            # terse (default)
boxman -v up         # + info-level detail
boxman up -vv        # + full [time LEVEL file:func] debug lines
boxman up -vvv       # also echo the underlying shell commands
boxman up -q         # warnings and errors only
```

The default level can also be set with the `BOXMAN_VERBOSITY` environment
variable (e.g. `BOXMAN_VERBOSITY=2`); any explicit `-v`/`-q` flag overrides it.

### SSH into VMs

```bash
# SSH into the gateway host (first VM)
boxman ssh

# SSH into a VM by name
boxman ssh cluster_1_node02

# List VMs and their state
boxman ps
# Id  Cluster    VM      State
# --  ---------  ------  -------
# 0   cluster_1  node01  running
# 1   cluster_1  node02  running

# Include provider-specific columns (virsh Id and Name for libvirt)
boxman ps -p
# Id  Cluster    VM      State    Virsh Id  Virsh Name
# --  ---------  ------  -------  --------  ---------------------------
# 0   cluster_1  node01  running  3         bprj__myproject__bprj_cluster_1_node01
# 1   cluster_1  node02  running  4         bprj__myproject__bprj_cluster_1_node02

# Output as JSON (combine with -p for full provider info). Every --json mode
# (ps, list, conf) prints only the JSON on stdout; log lines go to stderr
boxman ps --json
boxman ps -p --json

# SSH into a VM by its id from boxman ps
boxman ssh 0
boxman ssh 1
```

`provision`, `up` and `update` rewrite the project's `ssh_config`;
`provision` and `update` also add the cluster's admin key to every running
VM, logging in with `admin_pass`.

- **A VM that is not running** (shut off, paused, saved) is expected: it gets
  one warning, and keeps its `ssh_config` entry with the address from the
  file being rewritten, marked as coming from an earlier run. After a `virsh
  start` or `boxman control start` the entry usually still reaches it —
  libvirt gives a VM its old DHCP address back — and the next `boxman up` or
  `boxman update` refreshes it (`update` also adds the key). Only an entry
  exactly as boxman writes it is reused: an edited one, or one whose alias
  another `Host` line in the file names too, counts as no entry. An earlier
  address that another VM now reports, on any of its interfaces, is not
  kept, and a VM created in the same run never inherits one.
- **A running VM that does not get the key** — no address, the copy or the
  login check after it failed, an `admin_pass` reference that cannot be
  resolved or read, a missing public key — makes `provision` and `update`
  exit 2, naming it, once everything else has run (with none of the
  cluster's VMs running, the unusable `admin_pass` or key is a warning). So
  does a key pair that cannot be generated, an `ssh_config` that cannot be
  written, or `boxman.yml`'s `ssh.authorized_keys` that cannot be written
  to a cluster's workdir.
- **A cluster without `admin_pass`** gets no key, with a warning: its guests
  have to authorize the key themselves, as the ISO-boot boxes do.
- **Paths in `ssh_config`** (the `IdentityFile` of each VM and of the docker
  runtime's jump host) are written quoted, with `%` doubled, so a workspace,
  workdir or `admin_key_name` may hold blanks or `%`. A file written
  unquoted by an older boxman is still read, and rewritten quoted. A path
  OpenSSH cannot read back as written — one holding a double quote, a line
  break, `${`, or a backslash before a quote or backslash or at its end —
  fails the verb naming it, and leaves `ssh_config` as it was. So does a
  VM's alias, `<cluster>_<hostname>` (the hostname is the VM's key when it
  declares none), holding a space or tab, a quote, a backslash, `#`, `=`, or
  a pattern character (`*`, `?`, `!`, `,`): OpenSSH would not read it as the
  one literal alias. `boxman ssh` hands ssh the config path as one argument; in
  your own tasks, quote it: `ssh -F "${SSH_CONFIG}"`.

### Import VM images

`boxman import-image` defines a libvirt VM from a pre-built package
(disk image + domain XML + manifest). The manifest URI can be a local
file or an HTTP(S) URL:

````bash
# Local package (manifest + relative disk + xml on disk)
boxman import-image \
  --uri file:///srv/vm-packages/vendor-vm/manifest.json \
  --directory ~/myvms \
  --name my-imported-vm \
  --provider libvirt

# Remote manifest (downloaded once, cached)
boxman import-image \
  --uri https://internal.example.com/vms/lab-appliance-01/manifest.json \
  --directory ~/myvms \
  --name lab-appliance-01
````

Manifest schema and full reference: see [doc/image-management.md](doc/image-management.md).

### Healthy snapshot + reclaim workflows

The right ops, in order, for the snapshot lifecycle and disk hygiene:

- **Per-snapshot ritual** (online, lossless, seconds):
  - `boxman storage trim` — guest fstrim returns free clusters to the host
    *before* the head freezes into a read-only overlay
  - `boxman snapshot take --name <step> --compress-memory` — zstd
    (~71% reduction) the RAM dump immediately after the snapshot
- **Periodic maintenance** (between snapshots, lossless):
  - `boxman storage trim` — same as above, periodically
  - `boxman storage compact` — sparsify the live head once it has bulked
    up; preserves all snapshots
  - `boxman storage compress-snapshots` — retroactively compress any
    `.raw` memory files that pre-date `--compress-memory`
- **When older overlays grow** (lossy, drops some history):
  - `boxman snapshot collapse --to <stable-snap>` — merges every snapshot
    between `<stable-snap>` and the live head into the head; `<stable-snap>`
    and older snapshots remain revertable. Auto-shuts down the VM
    (`qemu-img rebase` is offline-only) and restarts it after. Refused
    while a snapshot on another branch (after a restore and a take) is
    built on `<stable-snap>`.
- **After restores, deletes and collapses**:
  - `boxman snapshot prune` — removes the files snapshots left behind that
    no snapshot records and no domain uses (overlays a restore put back,
    memory images, an interrupted restore's spare `.preserve` backups, the
    overlays of CD-ROM images restores left for later), after a prompt
    that lists them (`-y` skips it; `--dry-run` only lists). Each file is
    removable, kept with the reason, or unknown; only removable ones go,
    each only while it is still the file listed. `PATH ...` removes just
    those, all or nothing.

The "promote stable, drop pre-stable" pattern: take `pre-step-N` and
`post-step-N` while iterating; once step N is validated, run `snapshot
collapse --to post-step-N` to drop the noise. You keep one revertable
point per *stable milestone*, not one per attempt — total disk cost
stays bounded by milestone count.

```
═════════════════════════════════════════════════════════════════
  Per-snapshot ritual                Periodic maintenance
─────────────────────────────────────────────────────────────────
  storage trim                       storage trim
       │                             storage compact
       ▼                             storage compress-snapshots
  snapshot take                              │
       --compress-memory                     │
                                             ▼
                              ┌────────────────────────────────┐
                              │ storage df shows older         │
                              │ overlays growing despite       │
                              │ compact?  → collapse           │
                              └────────────────────────────────┘
═════════════════════════════════════════════════════════════════

  Snapshot chain before/after `boxman snapshot collapse --to step3`:

    Before:
      base ◄ step1 ◄ step2 ◄ step3 ◄ step4 ◄ step5 ◄ active
       (ro)  (ro)    (ro)    (ro)    (ro)    (ro)    (rw)
              │       │       │       │       │       │
           revertable      revertable       intermediates writes
                                            (full of overlay growth)

    After:
      base ◄ step1 ◄ step2 ◄ step3 ◄ active'
                                       │
                                       └─ writes from step4 + step5 +
                                          old active are merged in
                                          (zero-clusters skipped, so
                                           reclaim is often dramatic)

  step1, step2, step3 still revertable.
  step4, step5 are gone — both their qcow2 overlays AND their .raw / .raw.zst
  memory files are deleted, and libvirt's snapshot metadata is cleared.
═════════════════════════════════════════════════════════════════
```

Two distinct growth modes drive what to use when:

- **RAM dumps** (~equal to allocated guest RAM × snapshot count): mostly
  killed by `--compress-memory` / `storage compress-snapshots`. ~71%
  reduction at zstd-3, sub-second per GB. Cold-boot snapshots are also
  ~3× cheaper than warm — buffer/page cache fills RAM during operation.
- **Disk overlay growth** (depends on guest write rate during each
  snapshot's lifetime): the head shrinks via `storage compact`
  (`virt-sparsify`), but `virt-sparsify` operates on *one file* — the
  head — and can't safely touch read-only intermediates. If your bloat
  lives in *older* overlays (e.g. background daemons writing during
  long-lived snapshots), `compact` won't reclaim it. The only tool
  that does is `snapshot collapse`, which trades intermediate
  revertability for bulk reclaim.

### Disk reclaim and storage hygiene

VM qcow2 files can balloon to several times their real footprint over a
project's lifetime — guest deletes don't propagate without
`discard='unmap'`, sparse holes never get reclaimed, and snapshot memory
dumps land uncompressed at full RAM size. `boxman storage` addresses all
three:

```bash
# Read-only — see where space is going (per-disk + snapshot memory)
boxman storage df

# Run fstrim inside every running guest (via qemu-guest-agent)
boxman storage trim

# Compact qcow2 files. Auto-shuts down running VMs and restarts them.
# `auto` picks virt-sparsify when snapshots exist, qemu-img convert otherwise.
boxman storage compact

# Trim → compact → restart in one go
boxman storage optimize

# Compress snapshot memory .raw files (zstd, ~71% reduction at level 3).
# Restore is transparent — no flag needed at revert.
boxman snapshot take --name pre-upgrade --compress-memory
boxman storage compress-snapshots          # apply retroactively

# Remove the snapshot files nothing records or uses any more, after a
# prompt (--dry-run only lists; files changed in the last hour stay,
# unless --min-age says otherwise)
boxman snapshot prune --dry-run
boxman snapshot prune
```

`discard='unmap'` is now the default for *new* VMs across all four
disk-creation paths (`disk.py`, `bare_vm.py`, `cloudinit.py`,
`template_manager.py`). Existing VMs need a `virsh edit` + reboot to
pick it up — `boxman storage trim` warns when the attribute is missing.

The bundled docker runtime image already ships `guestfs-tools` (for
`virt-sparsify`) and `zstd`. On the local runtime, install both on
the host before the first `compact` / `compress-snapshots`.

Full reference, flag matrix, and troubleshooting:
[doc/storage.md](doc/storage.md).

## Advanced

### Docker and libvirt fight over the same firewall table

> For the networking model itself — modes, isolation, reconciliation —
> see [doc/network.md](doc/network.md).

**Symptom.** Guests get an address and can reach the host, but nothing past it.
Usually after a `systemctl restart docker`, a docker upgrade, or a reboot where
docker happened to start last. It presents as a slow or flaky network rather
than a firewall fault, because NAT keeps working and only forwarding is dead.

**Cause.** Docker and libvirt both write the `filter` table. Docker rebuilds
that table on every restart and leaves the FORWARD policy at `DROP`. libvirt's
rules — and boxman's own routed-network `FORWARD` rules — are collateral
damage, and nothing re-applies them.

Every base chain on the forward hook is evaluated, and **a drop or reject in
any one of them is final**; an accept only ends its own chain. libvirt's
ACCEPTs therefore cannot rescue a packet that docker's policy drops:

```text
  guest ──▶ [ FORWARD HOOK ] ──▶ internet
                   │
                   ├─ ip filter FORWARD .............. policy DROP   ◀ docker
                   │    -j DOCKER-USER      (empty)
                   │    -j DOCKER-FORWARD
                   │    LIBVIRT_FWI/FWO/FWX  ▓ empty, no jumps ▓  ◀ wiped
                   │
                   └─ ip6 filter FORWARD ............. policy accept

                        verdict = DROP
```

The nat table usually survives, so `LIBVIRT_PRT` still MASQUERADEs happily.
That mismatch is the tell.

**Fix — stop sharing the table.** Two settings; both are required, and either
one alone leaves the host broken in a different way.

```text
                   ├─ ip filter FORWARD .............. policy ACCEPT ◀ ip-forward-no-drop
                   ├─ ip6 filter FORWARD ............. policy accept
                   └─ ip libvirt_network forward ..... accept virbr* ◀ firewall_backend=nftables
                        verdict = ACCEPT
```

```text
  BEFORE                            AFTER
  ┌ table ip filter ─────────┐      ┌ table ip filter ─────────┐
  │  docker   ── rebuilds ───┼──╮   │  docker   ── rebuilds    │ harmless
  │  libvirt  ── collateral ◀┼──╯   └──────────────────────────┘
  └──────────────────────────┘      ┌ table ip libvirt_network ┐
                                    │  libvirt  ── untouchable │
                                    └──────────────────────────┘
```

Do them **in this order**. Step 2 restarts docker, which is the event that
wipes the shared table — so move libvirt out first. Stopping halfway then
costs you nothing you did not already have.

```bash
# 1. /etc/libvirt/network.conf  ->  firewall_backend = "nftables"
sudo systemctl restart virtnetworkd     # or libvirtd on monolithic builds

# 2. /etc/docker/daemon.json  ->  "ip-forward-no-drop": true
#    Check the engine knows it first -- dockerd refuses to start on an
#    unknown directive:  dockerd --help | grep ip-forward-no-drop
sudo systemctl restart docker

# 3. the flag stops docker *setting* DROP; it does not clear one it already
#    set. This one-off reset is the step everyone misses:
sudo iptables -P FORWARD ACCEPT
sudo ip6tables -P FORWARD ACCEPT        # docker manages v6 too
```

If your libvirt is too old for `firewall_backend` (before 10.10), step 1 is
unavailable: do steps 2–3 and then `sudo systemctl restart virtnetworkd` to
put libvirt's rules back, and accept that a docker restart will keep removing
them.

Verify:

```bash
nft list tables | grep libvirt          # libvirt now owns a private table
sudo iptables -S FORWARD | head -1      # -P FORWARD ACCEPT
sudo virsh net-destroy default && sudo virsh net-start default
```

Then the real test: a guest reaches the internet, and `systemctl restart
docker` leaves it reachable.

`python3 scripts/installer/check_prerequisites.py` detects both the acute case
(rules already gone) and the latent one (still fine, but the next docker
restart takes them), and offers these commands as a guided fix.

**Three things worth internalising:**

1. **This is not an iptables-vs-nftables problem.** On most current distros
   `iptables` is `iptables-nft` (check with `iptables --version`, which then
   reports `(nf_tables)`) — docker's "iptables filter table" *is* `table ip
   filter` in nftables. The fix is a **private table instead of a shared
   one**, not a change of framework.
2. **Rule order does not save you.** Being first in your own chain is
   irrelevant when a different base chain at the same hook drops the packet.
3. **firewalld is not the answer.** It does not relocate libvirt's rules and
   does not touch docker's FORWARD policy, so it fixes neither half. libvirt
   *does* re-apply its rules on firewalld's reload signal — but a docker
   restart never emits one, so that recovery hook never fires. Enabling it
   only adds a third forward-hook chain that ends in `reject`, which
   everything then has to be zoned past.

**Caveats.**

- `ip-forward-no-drop` makes host-wide forwarding default-accept. On a box
  routing guest subnets that is a deliberate posture change, not a free win.
- Once libvirt's own rules are protected, boxman's routed-network `FORWARD`
  rules are duplication. They are also what masks this fault — which is why
  the breakage tends to look partial.
- **This applies to the local runtime only.** Under `--runtime docker` the
  libvirt container has its own network namespace, so its tables are already
  isolated from the host's docker.

## Development

### Run boxman in development mode

````bash
cd $PROJECT_ROOT
PYTHONPATH=src:$PYTHONPATH python3 src/boxman/scripts/app.py <sub-command> <cmd-line-args>

# or export the PYTHONPATH
export PYTHONPATH=$PWD/src:$PYTHONPATH
python3 src/boxman/scripts/app.py <sub-command> <cmd-line-args>

# change to the development infra dir and provision the cluster
cd data/dev/minimal_ansible
python3 ../../../src/boxman/scripts/app.py provision
make set-default-env env=~/tmp/sandbox/test_cluster/env.sh
make set-current-env env=~/tmp/sandbox/test_cluster/env.sh
make ping
````

## Contributing

 - git clone
 - hack
 - git commit and push
 - test
 - submit pull request

## License

This project is licensed under the [MIT License](LICENSE).

## Boxman Commands

- `import-image` — import an image
- `image` — OCI registry image operations (see [Image Management](doc/image-management.md))
  - `image push` — push a qcow2 (and optional `vmimage.json` metadata) to an OCI registry
  - `image inspect` — inspect an OCI reference's manifest + metadata (no full download)
- `create-templates` — create template VMs from cloud images using cloud-init
- `list` — list all registered projects
- `provision` — provision a configuration
- `up` — bring up the infrastructure (provision if not created, start if powered off)
- `down` — bring down the infrastructure (save or suspend state)
- `destroy-runtime` — destroy the docker-compose runtime and clean up .boxman
- `destroy` — full teardown (VMs + networks + files + runtime + workspace
  workdir, except a file another VM still uses) with a `[y/N]` prompt; use
  `-y`/`--auto-accept` to skip the prompt
  and `--templates` to also remove template workdirs. Validates every path it
  would delete before starting, and stops at exit 2 without running the
  irreversible cleanup if the teardown did not complete — see
  [Teardown safety](#teardown-safety)
- `deprovision` — deprovision a configuration (VMs + networks). Exits 2 and
  skips the cleanup if any resource survived — see
  [Teardown safety](#teardown-safety)
- `snapshot` — manage snapshots of VMs
  - `snapshot take` — take a snapshot (`--compress-memory` zstd-compresses
    the memory dump; restore decompresses transparently)
  - `snapshot list` — list snapshots per VM
  - `snapshot log` — git-log-style aggregated view across all VMs:
    one row per unique snapshot name, with the list of VMs participating
    in each, ordered newest-first. ASCII tree with `|/` transitions when
    VM chains diverge. `--json` for machine output, `-n N` for limit,
    `--no-graph` to drop the leftmost column
  - `snapshot restore` — restore VM state from a snapshot
  - `snapshot delete` — delete a snapshot (handles external snapshots via
    `virsh blockcommit` for the simple case; non-current external snapshots
    must be dropped via `snapshot collapse`)
  - `snapshot collapse --to <name>` — merge every snapshot between
    `<name>` and the live head into the head; `<name>` and older remain
    revertable. Refused while another branch is built on `<name>`.
    Auto-shuts down the VM and restarts after (`qemu-img rebase` is
    offline). The big-reclaim hammer when older overlays have grown.
- `storage` — inspect and reclaim qcow2 disk space
  - `storage df` — per-VM table of virtual / allocated size, chain depth,
    snapshot count, snapshot memory total, reclaim estimate
  - `storage trim` — guest-side `fstrim` via `virsh domfstrim`
  - `storage compact` — host-side qcow2 reclaim (sparsify or
    `qemu-img convert`); auto-shuts down running VMs by default
  - `storage optimize` — orchestrator: trim → compact → restart
  - `storage compress-snapshots` — zstd-compress (or `--decompress`)
    snapshot memory `.raw` files retroactively
- `control` — control the state of VMs
  - `control suspend` — suspend VMs
  - `control resume` — resume VMs
  - `control save` — save the state of VMs to disk (libvirt *managed*
    save: the memory image belongs to libvirt and the next `up` or
    `control start` restores it automatically)
  - `control start` — start VMs
- `export` — export VMs
- `update` — apply config changes to a running project (add/remove VMs, update CPU/memory/disks)
- `import` — import VMs
- `run` — run tasks with the workspace environment loaded
- `ps` — show the state of VMs in the project (`-p` adds provider-specific columns, `--json` outputs JSON)
- `ssh` — ssh into a VM

## Teardown safety

`deprovision` and `destroy` will not throw away the state you need to try
again.

Teardown is **not transactional**: removals that already succeeded are not
rolled back, so one VM's disks can be gone before another VM's teardown fails.
What is protected is the *recovery state*. If any resource is left behind — or
if the teardown cannot be confirmed — the command exits 2 and does **not** run
the irreversible cleanup that follows it. The generated files (SSH keys,
inventory, `env.sh`), the workspace tree, the template workdirs, the docker
runtime and the project's cache entry all stay, so the project is still listed
by `boxman list` and the same command can be re-run to finish the job. Both
commands are idempotent, so re-running is the normal recovery.

The error names what survived. Fix that cause — start libvirtd, free the
network, stop whatever is holding the compose volumes — then run it again.

Details worth knowing:

- **How completion is judged.** For libvirt projects the teardown is confirmed
  against `virsh list --all --name`; a query that cannot be answered counts as
  unconfirmed, never as "nothing left". A docker-compose-only project is not
  given a libvirt dependency — its teardown is judged by the compose
  operations themselves.
- **Disks are only removed once the domain is confirmed gone.** A libvirt
  query that fails is not proof of absence, so an unreachable libvirtd leaves
  the disks alone instead of unlinking them under a guest that may still be
  running.
- **Only the storage the VM owns is removed, by boxman — never by libvirt.**
  Its boot disk, snapshot overlays and memory files (the files under the VM's
  own `<vm>.*` / `<vm>_snapshot_*` names in a cluster workdir, its overlays
  in a cluster's `disk_snapshot_dir` — the boot disk's that libvirt names
  as the VM's (its disks, the layers below them, the overlays its snapshots
  recorded), never by name, and a recorded extra disk's as part of its own
  chain, or of one only its snapshots record that is built on it — and the
  memory
  images its own snapshots recorded in a cluster workdir or
  `memory_snapshot_dir`) and the extra
  disks boxman recorded creating for it. Never: a CD-ROM or ISO it has
  attached (in either its live or its persistent definition), an
  `attach_only` (adopted) disk, anything outside the cluster workdirs (a
  memory image a snapshot recorded outside them and every
  `memory_snapshot_dir` is named in a warning instead), anything in a
  `memory_snapshot_dir` only named as one of its memory images (another
  VM's full name can begin with this one's: kept, and named), a
  symlink, or anything another VM uses directly, as a backing file or as
  the destination of a block job it runs (a block copy) — storage-pool
  volumes included — or that another VM's snapshot records as its memory
  image. A protected file is recognised by its
  identity as well as its path, so under a bind mount or a hard link too.
  One boxman may not look up — another user's VM keeping its disks in that
  user's home — is looked up with `sudo -n stat` where the provider runs
  `stat` under sudo (`use_sudo`, or `stat` in `force_sudo_commands`; local
  runtime only); one it still cannot keeps everything. A disk's backing chain goes
  as a whole or not at all, overlays first, so no kept disk loses its
  backing file. A VM that predates the ownership record has its declared
  disks removed by name.
  Before undefining, the teardown saves what it saw beside the boot disk
  (`.boxman-teardown-<vm>.json`) and records where in
  `~/.config/boxman/cache/teardown/<vm>.json`, so a teardown interrupted
  after the undefine and run again — wherever the boot disk was — decides
  with the first attempt's records, while reading again what each file
  still there depends on (a kept image may have been rebased since); both
  files are removed once nothing they protect is left (`destroy`, which
  removes the workspace, also drops a locator whose inventory went with
  it), and one that cannot be read or even looked up (a directory that
  cannot be searched) stops the retry with nothing removed. With the VM
  already gone and nothing saved, only boxman's own qcow2 images and
  memory files under the VM's names are removed, and its extra disks are
  kept. A file is taken for gone only when it is not there; one that
  cannot be looked up is kept. A CD-ROM or disk whose file no longer
  exists — a deleted seed ISO still attached — protects nothing and holds
  nothing back, for the VM being torn down and for VMs that are shut off.
  A *running* VM with a deleted file still attached can hold it open,
  with the images below it: it protects exactly the backing chain libvirt
  says it holds, and only when libvirt cannot say (no chain recorded, a
  block job running) does every teardown keep everything, named in a
  warning, until that file is detached or that VM stops. A VM that a
  parallel teardown undefines while this one checks — `deprovision` tears
  VMs down in parallel — holds nothing once libvirt lists neither its name
  nor its UUID; one merely renamed (`virsh domrename`) still uses its
  disks, so that check keeps everything. An extra disk
  moved to an overlay by a snapshot goes with its whole chain when every
  layer is provably its own (the disk at its recorded target, the
  recorded base at the bottom, each layer named for it in the same
  directory); otherwise the chain is kept whole. Every file
  kept is named in a warning; keeping it does not fail the command. (`virsh
  undefine --remove-all-storage` used to wipe and delete every
  storage-pool-listed file the VM referenced, ISOs included — #208.)
  Under `use_sudo: false`, the default, `qemu-img` runs as you and cannot
  open the disks libvirt creates (mode 0600, owned by root or
  `libvirt-qemu`), so the backing chain of a file you may not read is read
  through libvirt instead — its storage pool refreshed first, since libvirt
  describes a file as the pool last saw it. A chain libvirt cannot describe
  (a file in no storage pool, say) still keeps everything (#221).
- **`destroy` spares the files other VMs use.** Once the project's VMs are
  gone, and before the docker runtime is torn down, it runs the same
  host-wide check and removes the workspace except the files another VM
  uses, directly or as a backing file (known by path or by identity). Each
  stays, with the directories on the way to it, and is named in a warning;
  `destroy` still exits 0. The generated files it removes elsewhere (those
  `workspace.files`/`cluster.files` list, the SSH keys, `ssh_config`) get
  the same check; a docker-compose cluster's generated `docker-compose.yml`
  goes earlier, with the cluster, without it. If it cannot tell which files
  those are — the check fails, the workspace cannot be looked up (behind a
  directory that cannot be searched it is not "gone"), or a directory in it
  cannot be read — it exits 2 and keeps the workspace, the generated files,
  the runtime and the cache entry, like an incomplete teardown. The removal
  never follows a symlink, and stops, exiting 2 with the cache entry kept,
  at a directory on the way to a kept file, or a kept file, that is no
  longer the one the check found. It never crosses a mount point either: a
  filesystem or bind mount anywhere under the workspace of a libvirt
  project stops `destroy` at the check, exiting 2 with the rest of the
  workspace kept (the VMs and the disks they own are gone by then); unmount
  it, then run `destroy` again. A directory more than 256 levels deep in
  the workspace stops it the same way. Template workdirs (`--templates`)
  are removed without this check.
- **`destroy` validates its delete targets up front**, before any teardown
  starts. It refuses a path that is empty, relative, a symlink, your home
  directory, a filesystem root or mount point, a top-level path, or a
  directory containing a `.git`. A `workspace.path` typo aborts the command
  rather than deleting that tree.
- **`provision --force` deprovisions first**, so it now aborts instead of
  provisioning on top of resources it could not remove.

## Updating a Running Project

The `update` command applies incremental changes to an already-provisioned project.
Edit `conf.yml` and run `boxman update` to reconcile the live state with the config.

### What can be updated

- **Add VMs**: add new VM entries to a cluster's `vms:` section — they will be
  cloned from the base template, configured, and started
- **Remove VMs**: remove VM entries from the config — running VMs will be
  shut down, undefined, and the storage they own removed (see
  [Teardown safety](#teardown-safety)); with the config gone, the extra disks
  of a VM that predates the ownership record are kept
- **CPU and memory**: change `cpus` or `memory` on existing VMs — applied live
  (hot-plug) when possible, otherwise a restart is flagged
- **Add disks**: add new disk entries to a VM's `disks:` section — they will be
  created and attached
- **Grow disks**: increase the `size` of an existing disk — the disk image is
  resized in place (shrinking is not supported). On a VM with snapshots the
  image grown is the overlay the guest writes to; the snapshots keep the size
  they were taken at, and a restore goes back to it
- **Remove disks**: remove a disk entry from a VM's `disks:` section — the disk
  is detached, and **its image file is left on disk**. Boxman detaches only a
  disk it recorded attaching, still at the target it recorded, with the exact
  source it recorded. Anything else — a replacement disk at a reused target, a
  snapshot overlay, a disk attached by hand, a VM predating the record — is
  reported and left alone. A disk the VM's snapshots record is kept because
  libvirt cannot delete a snapshot of a disk the domain no longer has: delete
  those snapshots first (`boxman snapshot delete`), and the next `update`
  detaches it

A disk under snapshots is not at the path boxman recorded: a snapshot moves it
onto an overlay, and a restore onto another. `update` takes it for the declared
disk when every layer above the recorded file is one the VM's snapshots record
for that disk, and changes nothing on the VM otherwise, naming the reason — an
overlay no snapshot of it records, or snapshots or a backing chain that could
not be read.

### Restarts

Some changes cannot be applied to a live guest: raising a vCPU or memory
ceiling, adding or removing a CD-ROM drive (libvirt cannot hot-plug an IDE
or SATA drive; changing the ISO in an existing drive is still applied
live), and some shared-folder and memballoon changes. `update` writes them
to the persistent config and reports the VM as needing a restart. It does
**not** restart the guest by itself.

Detaching a disk is different: it is not written and waiting for a boot.
Nothing is detached until the guest is fully shut down (a paused guest is
not), so an ordinary reboot leaves the disk attached. Either shut the VM
down and run `update` again, or pass `--restart`, which shuts it down
cleanly, detaches, and starts it back up.

Pass `--restart` to let it. `--yes` does not imply `--restart` — it answers
the VM-removal prompt only.

### SSH access

`update` ends by rewriting `ssh_config` and adding the admin key to every
running VM. A VM that is not running is skipped with a warning and keeps its
entry; a running one that does not get the key fails the update (exit 2)
after everything else has run. See [SSH into VMs](#ssh-into-vms).

### What cannot be updated

- **Networks**: adding, removing, or modifying network definitions requires a
  full deprovision/provision cycle
- **Network adapters on existing VMs**: changing `network_adapters` on a VM that
  is already provisioned is not applied by update
- **Base image / template**: changing the `base_image` of an existing VM has no
  effect — the VM was already cloned from the original template
- **Hostname**: changing the `hostname` of an existing VM is not applied
  (cloud-init ran at first boot only)
- **Disk shrinking**: existing disks can only be grown, never shrunk

### Usage

```bash
# Preview what would change without applying
boxman update --dry-run

# Apply changes (prompts for confirmation before destroying VMs)
boxman update

# Apply changes without confirmation prompt for VM removal
boxman update --yes

# Also allow restarting guests for changes that cannot be applied live
boxman update --restart
```

## Tasks

Tasks are named shell commands defined in the `tasks:` section of `conf.yml`.
They run inside the workspace environment (env vars from `env_file`, then from
each of `workspace.extra_env_files`, your own, are loaded before execution),
with the working directory set to the task's `workdir:`, else
`workspace.workdir`, else `workspace.path`. The env file's relative paths
(`INVENTORY`, `SSH_CONFIG`, `ANSIBLE_CONFIG`) are handed to the task absolute,
under `workspace.path`, so they hold from any of those.

Placeholders like `{flags}` and `{tags}` are filled from CLI arguments:

```yaml
tasks:
  ping:
    description: "ping all hosts via ansible"
    command: ansible all {{ flags }} -m ansible.builtin.ping

  cmd:
    description: "run a shell command on all hosts"
    command: ansible all {{ flags }} -m ansible.builtin.shell -a

  site:
    description: "run the full site playbook"
    command: ansible-playbook {{ flags }} --become $ANSIBLE_SITE/site.yml {{ tags }} --

  playbook:
    description: "run a specific playbook"
    command: ansible-playbook {{ flags }} --become $ANSIBLE_SITE/{{ playbook }} {{ tags }} --

  ssh:
    description: "ssh to the gateway host"
    command: ssh -F "${SSH_CONFIG}" -t ${GATEWAYHOST}
```

> **Note on shell vs Jinja2 variables**: `$ANSIBLE_SITE`, `$SSH_CONFIG`, and
> `$GATEWAYHOST` use shell variable syntax so they are resolved at task
> execution time (after `env_file` is sourced). Using `{{ env("VAR") }}`
> would resolve at config-render time, before env.sh is loaded.

### Hooks: tasks around `boxman up`

`hooks:` names tasks that `boxman up` runs itself: `pre_up` before the
project is provisioned or started, `post_up` after it succeeded, each list in
order. A hook that fails stops `up` with an error. The `post_up` tasks get
`BOXMAN_UP_RECORD`, a record of the libvirt domains and networks this `up`
created. Without `hooks:`, `up` is unchanged. Details: [doc/hooks.md](doc/hooks.md).

```yaml
hooks:
  pre_up: [check]
  post_up: [configure]
```

### Usage examples

```bash
# Ping all hosts
boxman run ping

# Ping with ansible flags (limit to one host)
boxman run ping --flags "--limit node01"

# Run a shell command on all hosts
boxman run cmd -- hostname

# Run a multi-word shell command — everything after -- is joined into one
# argument, so ansible's -a receives the full string as a single value
boxman run cmd -- curl ifconfig.me
boxman run cmd -- uname -a

# Combine ansible flags with a multi-word shell command
boxman run cmd --flags "--limit cluster_1_control01" -- curl ifconfig.me

# Run the full site playbook
boxman run site

# Run site playbook limited to specific hosts
boxman run site --flags "--limit head01"

# Run site playbook with tags (use --tags placeholder, not --)
boxman run site --tags "--tags base,networking"

# Run site playbook limited to specific hosts and with tags
boxman run site --flags "--limit head01" --tags "--tags slurm"

# Run a specific playbook by name
boxman run playbook --playbook networking.yml

# Run a specific playbook with tags
boxman run playbook --playbook storage.yml --tags "--tags beegfs"

# SSH into the gateway host
boxman run ssh
```

> **`--` joins all tokens into one argument**: everything after `--` is
> space-joined and shell-quoted as a single string.  This is ideal for
> `cmd` where the shell command (e.g. `curl ifconfig.me`) must arrive as
> one argument to ansible's `-a`.  For ansible-playbook flags (`--limit`,
> `--tags`, etc.) use the `--flags` / `--tags` placeholders instead.
