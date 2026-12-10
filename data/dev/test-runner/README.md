# test-runner — disposable boxman test VM

All boxman test tiers (unit, smoke, integration) run inside this VM so test
side effects — docker networks, libvirt domains, downloaded cloud images —
never touch the host.

- 2 vCPU / 16 GB RAM / 100 GB system disk + 20 GB data disk. The system
  disk is sparse on the host. It is that large because `virt-clone` holds the
  whole size of a clone's disk against the free space of its pool: after a
  full integration tier a 60 GB disk had 35 GB free (container images, docker
  build cache and templates had the rest), and `dc-provider-staging`'s 40 GB
  clone was refused.
- Ubuntu 24.04 with `docker.io`, `python3-venv`, `git`, `rsync`
- `containerlab` (pinned, installed via its vendor script — it is not in the
  Ubuntu archive). The integration tier's hybrid libvirt + containerlab boxes
  shell out to `containerlab deploy`; without it `provision` aborts in
  `deploy_netlab()` *after* the network and VM already exist, and that
  leftover state then collides with every box that runs afterwards
  (`found 1 conflicts for network …`). Boxes whose node images are not
  publicly pullable (Arista cEOS, Cisco IOSvL2) still need those images
  loaded into the VM's docker by hand.
- `oras` (pinned, taken from the project's release and checked against the
  sha256 its checksum file lists; it is not in the Ubuntu archive either). A
  box whose base image is an `oci://` reference pulls it with `oras`;
  without it that box fails in `create-templates` (`oras CLI not found`).
- NAT network on `192.168.15.0/24` (chosen to not collide with the other
  projects on the dev host — check `virsh net-dumpxml` before changing it)
- Integration tier needs `/dev/kvm` *inside* the VM, i.e. nested
  virtualization on the host (`cat /sys/module/kvm_intel/parameters/nested`
  → `Y`). boxman already emits `cpu mode='host-passthrough'` in the domain
  XML, so no post-provisioning CPU change is needed; `make test-vm-up`
  verifies `/dev/kvm` is visible inside the guest (`make test-vm-check`).
- Two host-kernel quirks are handled via cloud-init (see `conf.yml`
  comments): the libvirtd AppArmor profile only allows the Debian
  `libvirt_iohelper` path (Rocky uses `/usr/libexec/...`), which breaks
  `snapshot-create-as`; and `vm.overcommit_memory=1` is needed because a
  box with a `max_memory` ceiling makes qemu pre-size its memory backend
  at the maximum (16 GB), which a 16 GB VM cannot mmap with the default
  heuristic.

## Usage (from the repo root)

```bash
make test-vm-up        # provision (one-time; downloads + builds the template), then check
make test-vm-up rebuild=1   # the same, rebuilding the base template first
make test-vm-check     # does the VM have what the integration tier needs?
make test-vm-sync      # rsync the repo into the VM, (re)install the venv
make test-vm-test      # default tiers (unit + smoke)
make test-vm-test tier=integration     # Docker + nested-KVM integration tier
make test-vm-test pytest_args="-k test_name"   # select specific tests
make test-vm-destroy   # full teardown (VM, network, workspace)
```

After changing code on the host, re-run `make test-vm-sync` before
`make test-vm-test` — the VM has its own copy of the tree.

## The base template outlives the config

`make test-vm-up` clones the VM from `test-runner-ubuntu-24.04-base-template`
and reuses that template when it is already there, however old.
`make test-vm-destroy` removes the VM and keeps the template. So a template
built before `conf.yml` installed a tool gives a VM without it: one built
before containerlab was added had none, and the integration tier failed on
every hybrid box.

`make test-vm-up` therefore ends with `make test-vm-check`, which runs
`check-tools.sh` in the VM. It asks for what the integration tier needs:

- `containerlab` and `oras`, at the versions `conf.yml` pins (the
  `CONTAINERLAB_VERSION=` and `ORAS_VERSION=` lines of its cloud-init, which
  the Makefile reads);
- `virt-sysprep` and `docker`, which come from Ubuntu packages;
- the disk `conf.yml` gives the VM (its template's `disk_size:`, which the
  Makefile reads too): the root filesystem may be a tenth short of it;
- `/dev/kvm`.

A pinned version must be a word of its own in what the tool's `version`
command prints, as both tools print it (`    version: 0.79.0`,
`Version:        1.3.6`). `1.3.6-rc.1`, `1.3.6+unreleased`, `1.3.60` and
`v1.3.6` are other versions to the check.

It prints one line for each and fails when one is missing, saying that the
base template predates the config. Rebuild the template and the VM:

```bash
make test-vm-destroy
make test-vm-up rebuild=1
```

`rebuild=1` passes `--rebuild-templates` to `boxman provision` (`up` takes
that flag too). It downloads the image and runs the whole cloud-init again,
so it is as slow as the first `make test-vm-up`. The `test-vm-destroy` comes
first because `provision` refuses a project whose VM exists.

Changing a pinned version takes the same rebuild: the check fails until the
template carries the new one. A new tool the tier needs is installed in
`conf.yml`'s guarded block, before the done-marker, and added to
`check-tools.sh`.

So does changing `disk_size`. The size is the template's, and a VM that
exists keeps the disk it was cloned with: a runner made while the disk was
60G is still 60G, and the check fails it (`MISSING  disk 100G: / is 58G`).
Rebuild it the same way: `make test-vm-destroy`, then
`make test-vm-up rebuild=1`.

The root filesystem is always a little smaller than the disk: the image has
two more partitions (EFI and `/boot`, about 1 GB) and ext4 keeps its own
tables and journal. A 60G disk gave a root of 58 GB, and a 100G one gives
about 97, which is 3% short. The check allows 10%, so that an image laid out
otherwise still passes; a runner from the 60G template is 42% short. What
that lets through is a `disk_size` raised by less than a tenth.

## Validate Docker SSH without the legacy AppArmor override

A runner provisioned before issue #84 was fixed may still have the old
`unix_chkpwd` local include from cloud-init. Temporarily empty it and reload
the enforcing profile before rebuilding the image, otherwise the stale
capability grants can hide a regression:

```bash
# Save and disable the old local include in the existing disposable runner.
ssh -F ~/workspaces/boxmandev/test-runner/ssh_config cluster_1_runner01 \
  'sudo cp -a /etc/apparmor.d/local/unix-chkpwd /tmp/unix-chkpwd.boxman-84 && \
   sudo truncate -s 0 /etc/apparmor.d/local/unix-chkpwd && \
   sudo apparmor_parser -r /etc/apparmor.d/unix-chkpwd'

make test-vm-sync
ssh -F ~/workspaces/boxmandev/test-runner/ssh_config cluster_1_runner01 \
  'cd ~/boxman/containers/docker && docker compose down && \
   docker compose build --no-cache'
make test-vm-test tier=integration pytest_args="-k test_ssh_into_container"

# Restore the runner's previous local include after the validation.
ssh -F ~/workspaces/boxmandev/test-runner/ssh_config cluster_1_runner01 \
  'sudo cp -a /tmp/unix-chkpwd.boxman-84 /etc/apparmor.d/local/unix-chkpwd && \
   sudo apparmor_parser -r /etc/apparmor.d/unix-chkpwd'
```

Freshly provisioned runners do not install that include and need no special
handling.
