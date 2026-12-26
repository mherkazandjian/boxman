# Boxman Tutorial: Fast Local VM Development

> **Docker Compose for VMs** -- declarative local clusters on libvirt/KVM,
> with instant snapshots and live scaling.

**Audience:** Engineers who work with cloud infrastructure (AWS, OpenStack, GCP, Azure)
and want a fast, local alternative for development and testing.

**What you'll need:**
- A Linux machine with 8+ GB RAM and ~50 GB free disk (bare metal or cloud instance with nested virt)
- sudo access
- ~30 minutes

**What you'll get:**
- A fully declarative VM cluster from a single YAML file
- Instant snapshots and restore (seconds, not minutes)
- Live CPU/memory/disk scaling without VM downtime
- Ansible automation out of the box

---

## Table of Contents

- [Chapter 1: Your First VM -- Provision, Break, Restore](#chapter-1-your-first-vm----provision-break-restore)
- [Chapter 2: Scaling -- Add VMs, Disks, Live Changes](#chapter-2-scaling----add-vms-disks-live-changes)
- [Chapter 3: Ansible Automation & the Matrix](#chapter-3-ansible-automation--the-matrix)

---

# Chapter 1: Your First VM -- Provision, Break, Restore

## 1.1 Install Libvirt

Boxman uses libvirt/QEMU under the hood. Install the virtualization stack for your distro:

### Arch Linux

```bash
sudo pacman -S libvirt qemu-full virt-install guestfs-tools sshpass dnsmasq
sudo systemctl enable --now libvirtd
sudo usermod -aG libvirt,kvm $USER
```

### Ubuntu / Debian

```bash
sudo apt update
sudo apt install -y \
  libvirt-daemon-system libvirt-clients qemu-kvm \
  virtinst guestfs-tools sshpass bridge-utils cloud-image-utils
sudo systemctl enable --now libvirtd
sudo usermod -aG libvirt,kvm $USER
```

### Fedora / RHEL / Rocky

```bash
sudo dnf install -y libvirt qemu-kvm virt-install guestfs-tools sshpass genisoimage
sudo systemctl enable --now libvirtd
sudo usermod -aG libvirt,kvm $USER
```

### Gentoo

```bash
sudo emerge --ask app-emulation/libvirt app-emulation/qemu \
  app-emulation/virt-manager app-emulation/guestfs-tools \
  net-dns/dnsmasq app-admin/sudo
sudo systemctl enable --now libvirtd        # systemd profile
# OpenRC profile instead:
#   sudo rc-update add libvirtd default && sudo rc-service libvirtd start
sudo usermod -aG libvirt,kvm $USER
```

> **USE flags:** build `app-emulation/qemu` with `QEMU_SOFTMMU_TARGETS="x86_64"`
> (so you get the `qemu-system-x86_64` system emulator) and
> `app-emulation/libvirt` with `USE="virt-network qemu"` (QEMU/KVM driver + the
> default NAT network). `virt-install` / `virt-clone` ship in
> `app-emulation/virt-manager`.

### NixOS

NixOS is declarative — enable the stack in `/etc/nixos/configuration.nix`
instead of installing packages imperatively:

```nix
virtualisation.libvirtd.enable = true;
programs.virt-manager.enable = true;
environment.systemPackages = with pkgs; [ virt-manager qemu guestfs-tools cloud-utils ];
users.users.<you>.extraGroups = [ "libvirtd" "kvm" ];
```

then apply it:

```bash
sudo nixos-rebuild switch
```

User-level CLI tools (e.g. `sshpass`, `rsync`) can still be installed
imperatively with `nix profile install nixpkgs#<pkg>`.

### Guix System

Guix System is declarative — add libvirt to your `operating-system` in
`/etc/config.scm`:

```scheme
(use-service-modules virtualization)          ; provides libvirt-service-type
;; in (services ...):
(service libvirt-service-type)
;; in your (user-account ...):
(supplementary-groups '("libvirt" "kvm" "wheel"))
```

then apply it:

```bash
sudo guix system reconfigure /etc/config.scm
```

User-level CLI tools can still be installed imperatively with
`guix install <pkg>`.

> **Important:** Log out and back in after adding yourself to the groups.

### Verify

```bash
virsh -c qemu:///system list
```

You should see an empty table. If it fails, check `systemctl status libvirtd`.

## 1.2 Install Boxman

```bash
python3 -m venv ~/boxman-env
source ~/boxman-env/bin/activate
pip install boxman
boxman --version
```

Or from source:

```bash
git clone https://github.com/mherkazandjian/boxman.git
cd boxman
pip install .
boxman --version
```

## 1.3 The Configuration File

Everything in Boxman is driven by a single YAML file. Here's what we'll use for Chapter 1
([tutorial1/conf.yml](tutorial1/conf.yml)):

```yaml
version: '1.0'
project: boxman_tutorial

provider:
  libvirt:
    uri: qemu:///system
    use_sudo: True
    ...

templates:
  ubuntu_base:
    name: ubuntu-24.04-tutorial-base
    image:
      uri: http://cloud-images-archive.ubuntu.com/releases/noble/...
      checksum: sha256:32a9d30d18803da72f5936cf2b7b...
    disk_size: 20G
    os_variant: ubuntu24.04
    cloudinit: |
      #cloud-config
      ...

workspace:
  path: ~/workspaces/boxman-tutorial

clusters:
  cluster_1:
    base_image: ubuntu-24.04-tutorial-base
    admin_user: admin
    admin_pass: {{ env("BOXMAN_ADMIN_PASS", default="boxman") }}

    networks:
      nat1:
        mode: nat
        ip:
          address: '192.168.10.1'
          netmask: '255.255.255.0'
          dhcp:
            range: { start: '192.168.10.2', end: '192.168.10.254' }

    vms:
      node01:
        hostname: node01
        clone_machine_id: auto  # auto (default), required, or off; see below
        clone_ssh_host_keys: auto  # same three values; fresh ssh host keys
        clone_hostname: auto       # same three values; the guest is named node01
        cpus: { sockets: 1, cores: 2, threads: 2 }
        memory: 2048
        max_vcpus: 16       # ceiling for live hot-scaling later
        max_memory: 16384   # ceiling for live hot-scaling later
        disks:
          - name: disk01
            target: vdb
            size: 2048
        network_adapters:
          - name: adapter_1
            network_source: 'nat1'
```

`virt-clone` assigns a new libvirt UUID and NIC MAC but copies the guest
filesystem verbatim — Linux's machine ID, the ssh host keys and the hostname
included. Boxman therefore runs a single offline `virt-sysprep` pass against
the shut-off clone, before changing interfaces or starting it. Three per-VM
keys select what that pass covers:

- `clone_machine_id` — give the clone its own `/etc/machine-id`;
- `clone_ssh_host_keys` — delete the inherited `/etc/ssh/ssh_host_*` keys and
  install a freshly generated set, owned `root:root` — private keys mode
  `0600`, public keys `0644`;
- `clone_hostname` — name the guest after its `hostname:`, or after its VM key
  when there is none (the same fallback the ssh alias uses, so the alias and
  the guest's own name agree), instead of after its template.

Each takes the same three values, and defaults to `auto`:

- `auto` (default) attempts the pass, but warns and continues if libguestfs
  cannot inspect an opaque, encrypted, or unsupported appliance;
- `required` fails closed and removes the new clone if the pass cannot be
  completed; use this for supported Linux templates that must never boot with
  the source identity;
- `off` leaves that property alone.

Both properties are handled in the *same* pass, because each invocation boots
a libguestfs appliance and cloning is already the slow step. A failure is
judged against the strictest policy among the enabled properties: a single
`required` property makes the whole pass fail closed and discards the clone.

When the pass degrades under `auto`, boxman says so twice: once beside the
clone, with the full cause, and once more as a summary at the **end** of
`up` / `provision` / `update` — one line per VM, naming the properties it may
have kept and why. It is printed however the run ends, including when another
VM's clone failed in the same batch. The per-clone warning is emitted from a worker process in the middle
of provisioning, thousands of lines before the prompt comes back, so the
closing summary is the one worth reading:

```
WARNING: 2 VM(s) may have kept identity from their template; the offline
         identity pass did not complete:
  bprj__demo__bprj_cluster_1_node01: may have kept its template's machine id and ssh
    host keys -- a required host tool is missing or not permitted
    (clone_machine_id=auto, clone_ssh_host_keys=auto)
  ...
```

`python3 scripts/installer/check_prerequisites.py --check-only` reports a missing
`virt-sysprep`, which is the usual cause, before you provision.

The inspection is non-interactive and limited to 300 seconds by default. Set
`provider.libvirt.virt_sysprep_timeout` in `boxman.yml` to another positive
number for unusually slow hosts.

Why the hostname matters: without `clone_hostname`, every clone booted under
its template's name — indistinguishable in logs, prompts and monitoring, and
wrong for anything keyed on the hostname, such as a slurm `NodeName` or a TLS
SAN. The name is written offline, so it is in place before first boot whether
or not the template seals cloud-init: `/etc/hostname` takes the value as
given (a dotted value is an FQDN), and loopback lines in `/etc/hosts` that
named the template now name the clone. When the guest has cloud-init, a
`cloud.cfg.d` drop-in sets `preserve_hostname: true` and drops cloud-init's
`update_etc_hosts` module from the clone's module lists (re-declared in the
drop-in; `cloud.cfg` itself is not edited) — a template whose own user-data
sets `hostname:` with `manage_etc_hosts` would otherwise have cloud-init write
the template's name back into `/etc/hosts` on every boot, and user-data
outranks any drop-in. A hostname that is not a
valid RFC 1123 name is refused before anything is created; a VM *key* that is
not (`my_vm`) only warns under `auto` and leaves the template's name in place
— declare `hostname:` to name it.

Why the ssh host keys matter: without `clone_ssh_host_keys`, every clone of
one template presents the template's host keys. Clients cannot tell two
clones apart by key, and root on any single clone holds the private host keys
of all of them. The keys are generated on the hypervisor and uploaded into
the guest rather than generated inside it, so this also works for a template
that seals cloud-init, for a guest that ships no `ssh-keygen`, and for a
guest whose architecture differs from the hypervisor's.

One consequence worth knowing: replacing host keys needs virt-sysprep's
`customize` operation, which *always* writes a fresh random `/etc/machine-id`
and cannot be told not to. A clone therefore gets a populated machine ID
rather than an empty one — a stronger guarantee, since it no longer depends
on the guest regenerating one at boot, and the reason to prefer `off` for
guests that do not do so has gone away. It does mean `clone_machine_id: off`
cannot be honoured while another identity property is enabled: boxman warns
and proceeds. Set every `clone_*` identity policy to `off` to skip the pass
entirely. First-boot behaviour is unaffected for ordinary templates: systemd
counts a boot as the first only when `/etc/machine-id` is missing or reads
`uninitialized`, not when it is empty, so the old truncation never triggered
`ConditionFirstBoot` either. Only two kinds of template lose their first-boot
semantics: one shipped with no `/etc/machine-id` at all, and, under
`clone_machine_id: off` with another property enabled, one whose file reads
`uninitialized`.

### How the pieces fit together

```mermaid
graph TD
    A["conf.yml\nsingle source of truth"] --> T["Template\nUbuntu 24.04 cloud image\n+ cloud-init baking"]
    A --> C["Cluster: cluster_1"]
    C --> N["Network: nat1\n192.168.10.0/24\nNAT + DHCP"]
    C --> V["VM: node01\n2 cores, 2GB RAM\nmax: 16 vCPU, 16GB"]
    V -->|"cloned from"| T
    V -->|"connected to"| N
    V --> D["Disk: disk01\n2GB qcow2"]

    style A fill:#3498db,color:#fff,stroke:none
    style T fill:#9b59b6,color:#fff,stroke:none
    style C fill:#2ecc71,color:#fff,stroke:none
    style N fill:#e67e22,color:#fff,stroke:none
    style V fill:#2ecc71,color:#fff,stroke:none
    style D fill:#e74c3c,color:#fff,stroke:none
```

**Key concepts:**

| Section | What it does |
|---|---|
| `templates` | Downloads a cloud image and bakes it with cloud-init (users, SSH, packages). This is a **one-time** operation -- the template is cached and reused. |
| `clusters` | Defines a group of VMs that share networks and SSH configuration. |
| `networks` | Libvirt virtual networks. `nat` mode gives VMs internet access via the host. |
| `vms` | Each VM is cloned from the template. `max_vcpus` and `max_memory` set the hot-scaling ceiling (we'll use this in Chapter 2). |
| `workspace` | Directory where boxman generates SSH configs, ansible inventory, and keys. |

### Libvirt network modes

> This is the short version. The full networking reference — diagrams per
> mode, the routed-network isolation contract, reconciliation rules and
> `shared_networks` — is in [doc/network.md](../network.md).

Per-cluster libvirt networks support `nat`, `route`, and `bridge` modes. `nat`
and `route` let libvirt create the Linux bridge; they take the `ip`, `mac`,
`bridge.stp`, and `bridge.delay` settings shown in the examples. Bridge mode is
different: it creates a named libvirt network that points at an **existing**
host Linux bridge.

```yaml
networks:
  migration:
    mode: bridge
    bridge:
      name: br-migration
    enable: true
    autostart: true

vms:
  node01:
    network_adapters:
      - name: migration
        network_source: migration
```

Create and administratively bring up `br-migration` in the libvirt daemon's
network namespace before running Boxman. For an authority-less URI such as
`qemu:///system`, Boxman verifies both that it is a Linux bridge and that its
`IFF_UP` flag is set before defining anything. It deliberately does not use
`operstate`: an up bridge with no attached ports commonly reports `unknown`.

Any authority-bearing URI, including `qemu+ssh://hv/system` and even
`qemu://localhost/system`, may reach a transport or daemon namespace different
from the Boxman process. Client-side `/sys` is therefore not authoritative;
the endpoint's libvirt daemon validates the bridge when the network starts.
Do not set `ip`, `mac`, `bridge.stp`, or `bridge.delay` in this block:
addressing and link policy belong to the host bridge. Boxman removes only the
libvirt network definition during teardown; it never deletes the underlying
bridge.

Use bridge mode when VMs should reference a stable libvirt network name while
different hypervisors map that name to their own bridge—for example, live
migration. Use top-level `shared_networks` when Boxman should create/manage a
shared Linux bridge on the **Boxman host** for direct VM, containerlab, or
Docker attachment instead. That can supply a bridge-mode network only with the
local runtime. A docker-compose libvirt runtime has a separate network
namespace: create its bridge inside that runtime (for example in a custom
runtime image/startup), not with host-level `shared_networks`.

Changing between `nat`/`route` and `bridge` also crosses bridge ownership:
libvirt deletes a managed `nat`/`route` bridge, while it preserves a host-owned
bridge. Use different bridge names for that transition (or omit the managed
side's `bridge.name` so Boxman reserves a safe automatic name before recreating
the network).

## 1.4 Provision

```bash
cd doc/tutorial/tutorial1
boxman provision
```

> Boxman prints terse, docker-compose-style progress by default; add
> `-v`/`-vv`/`-vvv` (before or after the sub-command) for more detail, `-q`
> for warnings and errors only, or set `BOXMAN_VERBOSITY`.

Behind the scenes, boxman:

1. Renders Jinja2 templates in the YAML
2. Downloads the Ubuntu cloud image (cached after first run in `~/.cache/boxman/images/`)
3. Creates the template VM via cloud-init (installs packages, creates admin user)
4. Defines libvirt networks
5. Clones `node01` from the template
6. Starts the VM, waits for DHCP, injects SSH keys
7. Generates `ssh_config` and ansible inventory in the workspace

Verify it's running:

```bash
boxman ps
```

```
Cluster    VM      State     IP
---------  ------  -------   --------------
cluster_1  node01  running   192.168.10.xxx
```

## 1.5 SSH In

```bash
boxman ssh
```

You're now inside `node01`. Poke around:

```bash
uname -a        # Linux node01 6.x ...
nproc           # 4 (2 cores x 2 threads)
free -m         # ~2GB
lsblk           # vda (root), vdb (2GB extra disk)
ip addr         # 192.168.10.x on the NAT network
exit
```

## 1.6 Take a Snapshot

```bash
boxman snapshot take --name "clean-state"
```

List it:

```bash
boxman snapshot list
```

```
vm: node01 (cluster cluster_1)
  Snapshot: clean-state - Description: boxman snapshot 2025-01-15T14:23:45
```

The description defaults to `boxman snapshot <UTC time>`; `-m "..."` gives your own. A VM
with none would show `(no snapshots)`. For the history of every VM at once, as a graph,
`boxman snapshot log`.

This captures the **entire VM state** -- disk, memory, running processes -- all of it.

## 1.7 Break It

SSH in and cause some damage:

```bash
boxman ssh

# Inside the VM:
sudo rm -rf /usr/bin/python3 /etc/hostname /var/log/*
echo "everything is broken" | sudo tee /etc/motd
exit
```

Try SSH again -- things are visibly wrong:

```bash
boxman ssh
# hostname is gone, python is missing, logs are wiped
cat /etc/motd   # "everything is broken"
exit
```

## 1.8 Restore

```bash
boxman snapshot restore --name "clean-state"
```

Now SSH back in:

```bash
boxman ssh

# Everything is back:
python3 --version    # works
cat /etc/hostname    # node01
ls /var/log/         # logs are back
cat /etc/motd        # original content
exit
```

**That took seconds.** Not minutes. Seconds.

## 1.9 How Does This Compare?

Here's how snapshot restore times compare across platforms for a small VM (2-4 GB disk):

![VM Snapshot Restore Time Comparison](assets/restore-time-comparison.svg)

| Platform | Typical Restore Time | Source |
|---|---|---|
| **Boxman (KVM/libvirt)** | **5 -- 30 seconds** | Local qcow2 COW, no network | 
| AWS EC2 (Fast Snapshot Restore) | 30s -- 2 minutes | [AWS Blog](https://aws.amazon.com/blogs/aws/new-amazon-ebs-fast-snapshot-restore-fsr/) |
| Azure Instant Restore | 1 -- 5 minutes | [Microsoft Learn](https://learn.microsoft.com/en-us/azure/backup/backup-instant-restore-capability) |
| OpenStack Snapshot | 2 -- 5 minutes | [CERN Cloud Guide](https://clouddocs.web.cern.ch/using_openstack/backups.html) |
| GCP Instant Snapshot | 2 -- 10 minutes | [Google Cloud Docs](https://docs.google.com/compute/docs/disks/create-instant-snapshots) |
| AWS EC2 (standard) | 5 -- 10+ minutes | [AWS Storage Blog](https://aws.amazon.com/blogs/storage/addressing-i-o-latency-when-restoring-amazon-ebs-volumes-from-ebs-snapshots/) |

**Why is boxman so fast?** KVM snapshots operate at the hypervisor level on local storage.
The qcow2 format uses copy-on-write -- a restore is essentially swapping a pointer back
to the snapshot's backing state. No network round-trips, no API overhead, no block-level
replication across availability zones.

---

# Chapter 2: Scaling -- Add VMs, Disks, Live Changes

In this chapter we'll scale the cluster **without reprovisioning** -- add a second VM, attach
a new disk, and hot-scale CPU and memory. The VMs stay up throughout.

We start from the same config as Chapter 1. The final scaled config is at
[tutorial2/conf-scaled.yml](tutorial2/conf-scaled.yml) for reference.

```bash
cd doc/tutorial/tutorial2
boxman provision
```

## 2.1 Add a Second VM

Edit your `conf.yml` and add `node02` under `vms` (or switch to `conf-scaled.yml`
which has all changes pre-applied):

```yaml
    vms:
      node01:
        # ... existing config unchanged ...

      node02:                 # <-- add this
        hostname: node02
        cpus:
          sockets: 1
          cores: 2
          threads: 2
        memory: 2048
        max_vcpus: 16
        max_memory: 16384
        disks:
          - name: disk01
            driver:
              name: qemu
              type: qcow2
            target: vdb
            size: 2048
        network_adapters:
          - name: adapter_1
            link_state: 'up'
            network_source: 'nat1'
```

Preview what will change:

```bash
boxman update --dry-run
```

Apply:

```bash
boxman update
```

Verify both VMs are running:

```bash
boxman ps
```

```
Cluster    VM      State     IP
---------  ------  -------   --------------
cluster_1  node01  running   192.168.10.x
cluster_1  node02  running   192.168.10.y
```

`node01` **never stopped**. Boxman cloned a new VM from the template and added it alongside.

```mermaid
graph LR
    subgraph "NAT Network: 192.168.10.0/24"
        N1["node01\n4 vCPU, 4GB RAM\ndisk01 + disk02"]
        N2["node02\n4 vCPU, 2GB RAM\ndisk01"]
    end
    H["Host"] -->|"boxman ssh node01"| N1
    H -->|"boxman ssh node02"| N2

    style N1 fill:#2ecc71,color:#fff,stroke:none
    style N2 fill:#3498db,color:#fff,stroke:none
    style H fill:#34495e,color:#fff,stroke:none
```

## 2.2 Add a Disk to node01

In the same config, add a second disk to `node01`:

```yaml
      node01:
        disks:
          - name: disk01
            driver: { name: qemu, type: qcow2 }
            target: vdb
            size: 2048
          - name: disk02          # <-- add this
            driver:
              name: qemu
              type: qcow2
            target: vdc
            size: 4096
```

```bash
boxman update --dry-run
# Shows: node01: add disk disk02 (4096 MB)

boxman update
```

Verify inside the VM:

```bash
boxman ssh node01
lsblk
# NAME   MAJ:MIN RM  SIZE RO TYPE MOUNTPOINTS
# vda    252:0    0   20G  0 disk /
# vdb    252:16   0    2G  0 disk
# vdc    252:32   0    4G  0 disk   <-- new!
exit
```

The disk was hot-attached. No reboot.

## 2.3 Live CPU and Memory Scaling

This is where `max_vcpus` and `max_memory` pay off. Change `node01`'s resources:

```yaml
      node01:
        cpus:
          sockets: 1
          cores: 4          # was 2
          threads: 2
        memory: 4096         # was 2048
```

```bash
boxman update
```

Verify -- the VM is still up:

```bash
boxman ssh node01
nproc       # 8 (4 cores x 2 threads)
free -m     # ~4GB
uptime      # still counting from original boot
exit
```

**No reboot, no downtime.** Boxman uses `virsh setvcpus` and `virsh setmem` under the hood
for live hot-plug. This works because we set `max_vcpus: 16` and `max_memory: 16384` at
creation time -- the QEMU process was started with headroom for scaling.

### Returning unused memory to the host

KVM only allocates host RAM for pages a guest has actually touched, but once touched,
a page stays allocated until the VM stops -- even after the guest frees it.
`memballoon` configures two complementary virtio-balloon memory-reclaim features:

- **free-page reporting** continuously hands unused guest pages back to the host;
- **autodeflate** releases ballooned memory as a last-resort safeguard before
  guest memory pressure triggers the OOM killer.

```yaml
      node01:
        memory: 2048
        memballoon:
          free_page_reporting: true   # guest returns freed pages to the host
          autodeflate: true            # release ballooned RAM under guest OOM pressure
          stats_period: 5             # optional; balloon stats sample interval (s)
```

Free-page reporting needs a Linux guest kernel >= 5.7 (all supported cloud images
qualify), **libvirt >= 6.9.0**, and **QEMU >= 5.1**. Autodeflate is supported by
QEMU/KVM with **libvirt >= 1.3.1** and **QEMU >= 2.9**. On older or incompatible
hosts, `virsh define` may reject or silently drop an unsupported setting. The
resulting libvirt domain gets both settings as attributes on the same balloon
device; verify with:

```bash
virsh dumpxml --inactive <vm> | grep -A2 memballoon
#   <memballoon model='virtio' freePageReporting='on' autodeflate='on'>
#     <stats period='5'/>
```

Changes to an active VM (including a paused or crash-preserved VM) are written
to the persistent config and take effect from the next boot; `boxman update`
reports `restart required` without restarting the guest automatically. It
keeps reporting that live-state drift until the guest boots with the new
persistent XML, and applies that XML idempotently (and removing the
`memballoon` block reconciles the VM back to the defaults).

> For many similar VMs, KSM can also deduplicate identical live pages
> across guests. KSM is a host-wide, operator-owned policy with CPU,
> capacity, NUMA, and trust-boundary trade-offs; Boxman does not enable it.
> See [Host Memory Deduplication with KSM](../ksm.md) for a bounded
> evaluation and measurement workflow.

## 2.4 Snapshot the Whole Cluster

```bash
boxman snapshot take --name "cluster-good-state"
boxman snapshot list
```

Both `node01` and `node02` are captured.

## 2.5 Build Something Worth Protecting

Let's put some real state in the VMs so the restore feels meaningful.

**On node01** -- start a web server:

```bash
boxman ssh node01

mkdir -p /tmp/webapp
cat > /tmp/webapp/index.html << 'HTML'
<html>
<body style="font-family: monospace; padding: 2em; background: #1a1a2e; color: #0f0;">
  <h1>node01 is alive</h1>
  <p>Served from a Boxman-managed VM.</p>
  <p>If you can read this, the restore worked.</p>
</body>
</html>
HTML
nohup python3 -m http.server 8080 --directory /tmp/webapp > /dev/null 2>&1 &
curl -s localhost:8080 | head -3
exit
```

**On node02** -- create a database:

```bash
boxman ssh node02

sudo apt install -y sqlite3
sqlite3 /tmp/mydata.db << 'SQL'
CREATE TABLE experiments (
    id INTEGER PRIMARY KEY,
    name TEXT,
    result TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
INSERT INTO experiments (name, result) VALUES ('baseline', 'PASS');
INSERT INTO experiments (name, result) VALUES ('stress-test', 'PASS');
INSERT INTO experiments (name, result) VALUES ('failover', 'PASS');
SQL
sqlite3 /tmp/mydata.db "SELECT * FROM experiments;"
exit
```

Now take a snapshot that captures all of this:

```bash
boxman snapshot take --name "apps-running"
```

## 2.6 Nuke Everything, Restore Everything

Destroy both VMs from the inside:

```bash
# Terminal 1: nuke node01
boxman ssh node01
sudo rm -rf /etc /usr /var /bin /sbin /tmp/webapp
# Connection drops -- the VM is wrecked

# Terminal 2: nuke node02
boxman ssh node02
sudo rm -rf /etc /usr /var /bin /sbin /tmp/mydata.db
# Connection drops
```

Both VMs are now unrecoverable through normal means. Restore:

```bash
boxman snapshot restore --name "apps-running"
```

Verify:

```bash
# Web server on node01
boxman ssh node01
curl -s localhost:8080 | head -3
# <html> ... "node01 is alive" ... 
exit

# Database on node02
boxman ssh node02
sqlite3 /tmp/mydata.db "SELECT * FROM experiments;"
# 1|baseline|PASS|...
# 2|stress-test|PASS|...
# 3|failover|PASS|...
exit
```

**Everything is back.** Web server, database, all data -- restored in seconds.

---

# Chapter 3: Ansible Automation & the Matrix

Boxman doesn't just provision VMs -- it generates a complete ansible workspace. In this
chapter we'll use it to bootstrap a cluster, deploy a live terminal demo, break it, and
resurrect it.

The full config for this chapter is at [tutorial3/conf.yml](tutorial3/conf.yml).

## 3.1 The Workspace

After provisioning, boxman auto-generates these files in your `workspace.path`:

```
~/workspaces/boxman-tutorial/
    env.sh                      # environment variables (INVENTORY, SSH_CONFIG, etc.)
    ssh_config                  # SSH config mapping hostnames to IPs + keys
    id_ed25519_boxman           # generated SSH key pair
    id_ed25519_boxman.pub
    ansible.cfg                 # pre-configured for this cluster
    inventory/
        01-hosts.yml            # auto-generated ansible inventory
```

You never have to write ansible inventory or SSH configs by hand. Boxman does it.

### Workspace Files

Chapter 3's config also uses `workspace.files` to provision ansible playbooks alongside
the infrastructure:

```yaml
workspace:
  path: ~/workspaces/boxman-tutorial

  files:
    ansible/bootstrap.yml: |
      ---
      - name: Bootstrap all nodes
        hosts: all
        become: true
        tasks:
          - name: Install base packages
            ansible.builtin.package:
              name: "{{ item }}"
              state: present
            loop: [vim, tmux, htop, tree, curl, cmatrix]

    ansible/cmatrix-start.yml: |
      ---
      - name: Start cmatrix in tmux on all nodes
        hosts: all
        become: true
        tasks:
          - name: Start cmatrix in a tmux session
            ansible.builtin.shell: |
              tmux kill-session -t matrix 2>/dev/null || true
              tmux new-session -d -s matrix 'cmatrix -b -u 4'
```

### Tasks

The config also defines named tasks -- shortcuts for common commands:

```yaml
tasks:
  ping:
    description: "ping all hosts"
    command: ansible all {{ flags }} -m ansible.builtin.ping

  cmd:
    description: "run a shell command on all hosts"
    command: ansible all {{ flags }} -m ansible.builtin.shell -a

  bootstrap:
    description: "install base packages and cmatrix"
    command: ansible-playbook {{ flags }} --become ansible/bootstrap.yml

  cmatrix-start:
    description: "start the Matrix in tmux on all nodes"
    command: ansible-playbook {{ flags }} --become ansible/cmatrix-start.yml
```

### How `boxman run` works

```mermaid
sequenceDiagram
    participant You
    participant Boxman
    participant Workspace
    participant Ansible
    participant VMs

    You->>Boxman: boxman run ping
    Boxman->>Workspace: source env.sh
    Workspace-->>Boxman: SSH_CONFIG, INVENTORY, ANSIBLE_CONFIG, GATEWAYHOST
    Boxman->>Ansible: ansible all -m ping
    Ansible->>VMs: SSH (via generated ssh_config)
    VMs-->>Ansible: pong
    Ansible-->>You: SUCCESS
```

## 3.2 Provision

If you're continuing from Chapter 2, deprovision first:

```bash
cd doc/tutorial/tutorial2
boxman deprovision --cleanup
```

Then provision with the Chapter 3 config:

```bash
cd doc/tutorial/tutorial3
boxman provision
```

## 3.3 Running Commands

List available tasks:

```bash
boxman run --list
```

```
Task             Description
---------------  -----------------------------------------------
ping             ping all hosts via ansible
cmd              run a shell command on all hosts
bootstrap        install base packages and cmatrix on all nodes
cmatrix-start    start cmatrix in tmux on all nodes
cmatrix-stop     stop cmatrix on all nodes
```

Run them:

```bash
# Ping all hosts
boxman run ping

# Run a command on all hosts
boxman run cmd -- hostname
boxman run cmd -- uptime

# Limit to a single host
boxman run cmd -- --limit node01 free -m
```

## 3.4 Bootstrap the Cluster

Install packages (including cmatrix) on all nodes:

```bash
boxman run bootstrap
```

This runs the `ansible/bootstrap.yml` playbook, which installs `vim`, `tmux`, `htop`,
`tree`, `curl`, and `cmatrix` on every VM in the cluster.

## 3.5 The Matrix Demo

This is the moment. We'll start the Matrix rain on all VMs, take a live snapshot,
destroy everything, and watch the Matrix resurrect.

### Step 1: Start the Matrix

```bash
boxman run cmatrix-start
```

SSH into a node and attach to the tmux session to see it:

```bash
boxman ssh node01
tmux attach -t matrix
```

You should see green characters cascading down the terminal -- the Matrix is running.

Detach from tmux with `Ctrl-b d`, then `exit` the SSH session.

### Step 2: Take a Live Snapshot

A snapshot of a running VM captures its state **including running processes and memory**:

```bash
boxman snapshot take --name "matrix-running"
```

Each VM pauses while its memory is written, then carries on: the Matrix is still running.

### Step 3: Destroy Everything

Open a separate terminal and nuke node01:

```bash
boxman ssh node01
sudo rm -rf /usr /bin /etc /var /sbin
# Connection drops. The Matrix is dead.
```

Do the same to node02:

```bash
boxman ssh node02
sudo rm -rf /usr /bin /etc /var /sbin
# Connection drops.
```

Both VMs are completely destroyed. No SSH, no processes, nothing.

### Step 4: Restore

```bash
boxman snapshot restore --name "matrix-running"
```

### Step 5: The Matrix Lives

SSH back into node01 and reattach to the tmux session:

```bash
boxman ssh node01
tmux attach -t matrix
```

**The Matrix rain is still falling.** The process was captured in the live snapshot and
resumed exactly where it was. Not restarted -- *resumed*.

This is what a live snapshot restore looks like: the VM's entire state -- disk, memory,
running processes -- is rewound to the exact moment the snapshot was taken.

## 3.6 The Auto-Bootstrap Pattern

Here's the workflow that makes Boxman shine for daily development:

```mermaid
graph LR
    P["1. Provision\nboxman provision"] --> B["2. Bootstrap\nboxman run bootstrap"]
    B --> S["3. Snapshot\nboxman snapshot take\n--name golden"]
    S --> E["4. Experiment\nbreak things,\ntest ideas"]
    E --> R["5. Restore\nboxman restore"]
    R --> E

    style P fill:#3498db,color:#fff,stroke:none
    style B fill:#2ecc71,color:#fff,stroke:none
    style S fill:#9b59b6,color:#fff,stroke:none
    style E fill:#e67e22,color:#fff,stroke:none
    style R fill:#e74c3c,color:#fff,stroke:none
```

```bash
# One-time setup
boxman provision
boxman run bootstrap
boxman snapshot take --name "golden"

# Daily workflow
#   ... experiment, break things, test ideas ...
boxman restore    # back to golden in seconds
#   ... experiment again ...
```

Your entire dev environment is:
- **Defined** in a single YAML file
- **Provisioned** with one command
- **Restorable** in seconds
- **Version-controlled** alongside your code

---

## Cleanup

When you're done with the tutorial:

```bash
boxman deprovision --cleanup
```

This removes all VMs, networks, SSH keys, and generated workspace files.

---

## Quick Reference

| Command | What it does |
|---|---|
| `boxman provision` | Create everything from conf.yml |
| `boxman ps` | Show VM status |
| `boxman ssh [vm]` | SSH into a VM |
| `boxman update` | Apply config changes (add VMs, disks, scale CPU/RAM) |
| `boxman update --dry-run` | Preview what would change |
| `boxman snapshot take --name X` | Capture VM state, memory included (a running VM pauses, then carries on) |
| `boxman snapshot list` | List all snapshots |
| `boxman snapshot restore --name X` | Restore to a named snapshot |
| `boxman restore` | Restore to the current snapshot: the last one taken or restored |
| `boxman run --list` | List available tasks |
| `boxman run <task> [-- args]` | Run a named task |
| `boxman deprovision --cleanup` | Tear everything down |
