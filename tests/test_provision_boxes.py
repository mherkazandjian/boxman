"""
Integration tests for box provisioning.

Discovers all box directories under boxes/ that contain a conf.yml,
provisions each box, then verifies VM resources (SSH, OS, disks, NICs,
CPU, memory) match the declared configuration.

Requires a working libvirt/KVM environment on the host.

Before create-templates, each box's base-image URLs are probed with
scripts/check_box_images.py; one the mirror has removed fails the box at
once, naming the template and URL. ``make check-box-images`` runs the same
check across every box without provisioning anything.

Usage:
    make test-provision                                          # all boxes
    make test-provision pytest_args="-k tiny-libvirt-rocky-9"    # single box
    make test-provision verbose=1                                # verbose
"""

import base64
import dataclasses
import glob
import hashlib
import importlib.util
import ipaddress
import os
import re
import shlex
import time

import invoke
import pytest
import yaml

from boxman.guest_identity import SSH_HOST_KEY_TYPES
from boxman.providers import primary_provider_type, provider_spec
from boxman.utils.hostnames import hostname_or_key, hostname_problem
from boxman.utils.jinja_env import create_jinja_env

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

BOXMAN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOXES_DIR = os.path.join(BOXMAN_DIR, "boxes")
IMAGE_CHECKER = os.path.join(BOXMAN_DIR, "scripts", "check_box_images.py")


def _load_image_checker():
    """scripts/check_box_images.py is a dev script, not a package module."""
    spec = importlib.util.spec_from_file_location("boxman_box_image_checker", IMAGE_CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


image_checker = _load_image_checker()

# ---------------------------------------------------------------------------
# OS variant → /etc/os-release ID mapping
# ---------------------------------------------------------------------------

OS_VARIANT_TO_ID = {
    "ubuntu24.04": "ubuntu",
    "rocky9": "rocky",
    "centos7.0": "centos",
    # libvirt/osinfo calls it archlinux; /etc/os-release says ID=arch
    "archlinux": "arch",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(cmd, warn=False):
    """Run a shell command and return the invoke Result."""
    ctx = invoke.context.Context()
    return ctx.run(cmd, hide=True, warn=warn, in_stream=False)


def discover_boxes():
    """Return sorted list of box directories that contain a conf.yml.

    Boxes meant for the docker runtime (``*-docker-runtime``) are
    excluded: driven with the local runtime their ``use_sudo: False``
    provider config collides with sudo-owned templates on the host, so
    ``create-templates`` fails and every parametrized test skips
    (issue #81). They are covered under the docker runtime by
    ``tests/test_lifecycle_e2e.py`` instead.

    ISO-boot boxes (``*-iso-boot``) are excluded too, and for a more basic
    reason: they have no ``templates:`` block and deliberately never
    provision a login. They boot a distro from an installer/live ISO and
    stop there, so there is no admin user, no injected key and no
    ``ssh_config`` for the assertions below to use -- every test in this
    class would fail on them by design rather than find a defect. What
    they *do* need verifying -- ISO downloaded and checksummed, CDROM
    attached, boot devices configured -- is covered deterministically by
    tests/test_iso_boot_boxes.py and documented per box in their README.
    (The effective boot order is deliberately not asserted here: virt-install
    does not honour the requested ordering for --cdrom installs, which the
    per-box READMEs explain.)

    ``proxmox-nested-ceph-cluster`` is excluded by name: it spans two physical
    hosts joined by a VXLAN and boots a locally built Proxmox auto-install ISO,
    none of which exists on a single CI host. Its config shape is pinned by
    tests/test_proxmox_nested_box.py instead.

    ``talos-unattended`` is excluded by name: ``boxman up`` runs its guarded
    install hooks, which need private site inputs and dedicated capacity.
    Its Talos guests have no ssh by design. Public pins, config generation
    and the driver contract have dedicated deterministic box/driver tests;
    real cluster acceptance needs a separately booked lab.
    """
    pattern = os.path.join(BOXES_DIR, "*/conf.yml")
    excluded_suffixes = ("-docker-runtime", "-iso-boot")
    excluded_names = ("proxmox-nested-ceph-cluster", "talos-unattended")
    return sorted(
        os.path.dirname(p) for p in glob.glob(pattern)
        if not os.path.basename(os.path.dirname(p)).endswith(excluded_suffixes)
        and os.path.basename(os.path.dirname(p)) not in excluded_names
    )


def parse_box_config(box_dir):
    """Render the Jinja2 conf.yml and return the parsed YAML dict."""
    jinja_env = create_jinja_env(box_dir)
    # Set BOXMAN_CONF_DIR so templates that reference it resolve correctly
    os.environ.setdefault("BOXMAN_CONF_DIR", box_dir)
    template = jinja_env.get_template("conf.yml")
    rendered = template.render()
    return yaml.safe_load(rendered)


def ssh_cmd(ssh_config_path, host, command, retries=8, backoff=3):
    """Run *command* on *host* via SSH, retrying on failure.

    Returns the invoke Result on success, or calls ``pytest.fail`` after
    exhausting all retries.
    """
    ssh = (
        f"ssh -F {ssh_config_path} "
        f"-o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null "
        f"-o ConnectTimeout=10 "
        f"{host} {command}"
    )
    last_err = None
    for attempt in range(1, retries + 1):
        result = _run(ssh, warn=True)
        if result.ok:
            return result
        last_err = result.stderr.strip()
        if attempt < retries:
            time.sleep(backoff * attempt)

    pytest.fail(
        f"SSH command failed after {retries} attempts on {host}: "
        f"{command!r}\nLast stderr: {last_err}"
    )


def cluster_provider(config, cluster):
    """The provider of *cluster*: its own ``provider:``, else the project's
    first, as boxman resolves it."""
    return cluster.get("provider") or primary_provider_type(config)


def cluster_vms(config, cluster):
    """``{name: config}`` of the VMs *cluster* declares, as boxman reads them.

    Under config version 1.0 they are its ``vms:``. Under 2.0 a cluster's
    units are its ``boxes:`` (``vms:`` is still read), and they are VMs only
    where the provider manages VMs: a docker-compose cluster's boxes are
    containers.
    """
    if str(config.get("version", "1.0")).strip() in ("1", "1.0"):
        return cluster.get("vms") or {}
    spec = provider_spec(cluster_provider(config, cluster))
    if spec is None or spec.scope != "vm":
        return {}
    return (cluster["boxes"] if "boxes" in cluster else cluster.get("vms")) or {}


def iter_vms(config):
    """Yield (cluster_name, vm_name, vm_config) for every VM in *config*
    (:func:`cluster_vms`)."""
    for cluster_name, cluster in (config.get("clusters") or {}).items():
        for vm_name, vm_cfg in cluster_vms(config, cluster).items():
            yield cluster_name, vm_name, vm_cfg


def vms_or_skip(config):
    """The VMs of *config*, as :func:`iter_vms` yields them.

    Skips the test when the box declares none. A test that walks no VM
    passes having checked nothing, which is how every VM test of a
    version-2.0 box passed while this file read only ``vms:``.
    """
    vms = list(iter_vms(config))
    if not vms:
        clusters = ", ".join(
            f"{name} ({cluster_provider(config, cluster)})"
            for name, cluster in (config.get("clusters") or {}).items())
        pytest.skip(f"this box declares no VM; its clusters: {clusters}")
    return vms


def get_ssh_config_path(config, cluster_name):
    """Derive the ssh_config path for a cluster from the workspace path."""
    workspace_path = os.path.expanduser(config["workspace"]["path"])
    cluster = config["clusters"][cluster_name]
    ssh_config_name = cluster.get("ssh_config", "ssh_config")
    return os.path.join(workspace_path, ssh_config_name)


def get_ssh_host(cluster_name, vm_name, vm_cfg):
    """Return the SSH host alias that boxman generates: <cluster>_<hostname>."""
    hostname = hostname_or_key(vm_name, vm_cfg)
    return f"{cluster_name}_{hostname}"


def get_os_id(config):
    """Extract the expected /etc/os-release ID from the first template's os_variant."""
    templates = config.get("templates", {})
    for tmpl in templates.values():
        os_variant = tmpl.get("os_variant", "")
        return OS_VARIANT_TO_ID.get(os_variant, os_variant)
    return ""


def get_os_id_for_vm(config, cluster_cfg, vm_cfg):
    """
    Resolve the expected /etc/os-release ID for a single VM by looking
    up the effective ``base_image`` (VM-level > cluster-level fallback)
    and finding its ``os_variant`` in the ``templates:`` section.

    Fixes multi-template boxes like ``hybrid-two-vms-cloudinit`` where
    different VMs use different templates — the old get_os_id() returned
    the first template's OS for all VMs.
    """
    base_image = vm_cfg.get("base_image") or cluster_cfg.get("base_image")
    if base_image:
        for tmpl in config.get("templates", {}).values():
            if tmpl.get("name") == base_image:
                os_variant = tmpl.get("os_variant", "")
                return OS_VARIANT_TO_ID.get(os_variant, os_variant)
    # Fallback to first-template lookup for boxes without explicit base_image.
    return get_os_id(config)


#: Printed by the guest, one line per host key that exists:
#: ``KEY <type> <owner>:<mode> <fingerprint>``. Single-quoted as a whole so
#: the local shell leaves the ``$(...)`` for the guest to expand, and free of
#: inner single quotes for the same reason.
HOST_KEY_PROBE = (
    "'for t in " + " ".join(SSH_HOST_KEY_TYPES) + "; do "
    "f=/etc/ssh/ssh_host_${t}_key; "
    "if [ -f $f ]; then "
    "echo KEY $t $(stat -c %U:%a $f) "
    "$(ssh-keygen -lf $f.pub | cut -d\" \" -f2); "
    "fi; done'"
)


def get_base_image(cluster_cfg, vm_cfg):
    """The template a VM is cloned from (VM-level overrides cluster-level)."""
    return vm_cfg.get("base_image") or cluster_cfg.get("base_image")


def ssh_pubkey_fingerprint(pubkey_line):
    """``SHA256:...`` for an authorized-keys style line, as ssh-keygen -l prints it.

    Computed here rather than by piping virt-cat into ``ssh-keygen -lf -``:
    a pipeline reports the *last* command's exit status, so a failed virt-cat
    would look like a success with empty output.
    """
    parts = pubkey_line.split()
    if len(parts) < 2:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except Exception:
        return None
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode()
    return "SHA256:" + digest.rstrip("=")


def template_host_key_fingerprints(base_image):
    """Fingerprints of *base_image*'s own host keys, read offline.

    Tries virt-cat unprivileged first, then under ``sudo -n``: libguestfs
    talks to the session libvirt URI by default, which cannot see a
    system-URI template domain.

    Returns an empty dict when the template disk cannot be read at all — the
    hypervisor may have no libguestfs tools, or no passwordless access. The
    caller reports that rather than passing quietly, because an empty dict
    makes the clone-vs-template comparison vacuous.
    """
    for prefix in ("", "sudo -n "):
        fingerprints = {}
        for key_type in SSH_HOST_KEY_TYPES:
            pub = f"/etc/ssh/ssh_host_{key_type}_key.pub"
            result = _run(f"{prefix}virt-cat -d {base_image} {pub}", warn=True)
            if not result.ok or not result.stdout.strip():
                continue
            fingerprint = ssh_pubkey_fingerprint(result.stdout.strip())
            if fingerprint:
                fingerprints[key_type] = fingerprint
        if fingerprints:
            return fingerprints
    return {}


def is_direct_boot(vm_cfg):
    """ISO/PXE VMs are installed, not cloned: no clone identity applies."""
    boot_order = vm_cfg.get("boot_order") or ["hd"]
    return boot_order[0] in ("cdrom", "network")


def expected_guest_hostname(vm_name, vm_cfg):
    """The name a clone's guest should carry, mirroring boxman's resolver.

    ``hostname:`` when declared, else the VM key when that is a valid
    hostname; None when ``clone_hostname: off`` leaves the template's name.
    """
    if vm_cfg.get("clone_hostname", "auto") == "off":
        return None
    declared = vm_cfg.get("hostname")
    if declared is not None:
        return str(declared)
    return vm_name if hostname_problem(vm_name) is None else None


def template_names(config, base_image):
    """Every name the template went by: its domain name, and the hostname
    and fqdn its own cloud-init declared -- which is what the template's
    guest actually called itself, and what a stale /etc/hosts line carries.
    """
    names = {base_image} if base_image else set()
    for tmpl in (config.get("templates") or {}).values():
        if tmpl.get("name") != base_image:
            continue
        userdata = tmpl.get("cloudinit")
        if not isinstance(userdata, str):
            continue
        try:
            data = yaml.safe_load(userdata) or {}
        except yaml.YAMLError:
            continue
        for key in ("hostname", "fqdn"):
            if isinstance(data.get(key), str):
                names.add(data[key])
    return names


#: The guest's static hostname; /etc/hostname where there is no hostnamectl.
GUEST_NAME_PROBE = "'hostnamectl --static 2>/dev/null || cat /etc/hostname'"

#: Changes on every boot, so a reboot that silently did not happen is caught.
BOOT_ID_PROBE = "cat /proc/sys/kernel/random/boot_id"

#: The probe's last line when getent answered: found, and not found.
GETENT_ANSWERED = ("getent-status=0", "getent-status=2")


def resolve_probe(name):
    """A guest command that looks *name* up and prints getent's exit status.

    The status is printed, not returned: ssh_cmd retries any non-zero exit,
    and a name that does not resolve is the answer hoped for here. ``--``
    ends getent's options, so a name such as ``--help`` is looked up rather
    than obeyed; the whole command is quoted once more for the remote shell.
    """
    inner = ("if command -v getent >/dev/null; then "
             f"getent hosts -- {shlex.quote(name)}; echo getent-status=$?; "
             "else echo getent-status=missing; fi")
    return shlex.quote(inner)


def resolved_lines(output, host, name):
    """The ``getent hosts`` lines in a :func:`resolve_probe` output.

    Fails unless getent actually answered: a guest without it, or a lookup
    that failed for another reason, would otherwise read as "not found".
    """
    lines = output.splitlines()
    status = lines.pop().strip() if lines else ""
    assert status in GETENT_ANSWERED, (
        f"{host}: could not check whether {name!r} still resolves: "
        f"{status or 'the probe printed nothing'}")
    return [line for line in lines if line.strip()]


def assert_guest_names(config):
    """Every cloned VM carries its own name and no longer resolves its
    template's to itself (#200). Returns how many VMs were checked."""
    checked = 0
    for cluster_name, vm_name, vm_cfg in iter_vms(config):
        if is_direct_boot(vm_cfg):
            continue
        expected = expected_guest_hostname(vm_name, vm_cfg)
        if expected is None:
            continue
        cluster_cfg = config["clusters"][cluster_name]
        ssh_config = get_ssh_config_path(config, cluster_name)
        host = get_ssh_host(cluster_name, vm_name, vm_cfg)

        actual = ssh_cmd(ssh_config, host, GUEST_NAME_PROBE).stdout.strip()
        assert actual == expected, (
            f"{host}: static hostname is {actual!r}, expected {expected!r}")

        for old in template_names(config, get_base_image(cluster_cfg, vm_cfg)):
            if old.lower() == expected.lower():
                continue
            found = resolved_lines(
                ssh_cmd(ssh_config, host, resolve_probe(old)).stdout, host, old)
            for line in found:
                address = line.split()[0]
                assert not (address.startswith("127.") or address == "::1"), (
                    f"{host}: still resolves its template's name {old!r} to "
                    f"itself ({line.strip()})")
        checked += 1
    return checked


def get_expected_vcpus(vm_cfg):
    """Compute expected vCPU count from sockets × cores × threads."""
    cpus = vm_cfg.get("cpus", {})
    return (
        cpus.get("sockets", 1)
        * cpus.get("cores", 1)
        * cpus.get("threads", 1)
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


#: how much of a failed run's stdout a failure shows
OUTPUT_TAIL_LINES = 40

_COLOURS = re.compile(r"\x1b\[[0-9;]*m")


def what_it_printed(result):
    """The end of a boxman run's stdout, and its stderr, for a failure.

    boxman logs to stdout, its errors included: a message made of stderr
    alone read ``create-templates failed for <box>:`` and nothing more.
    """
    lines = _COLOURS.sub("", result.stdout or "").rstrip().splitlines()
    shown = "\n".join(lines[-OUTPUT_TAIL_LINES:]) or "(nothing)"
    kept = (f"the last {OUTPUT_TAIL_LINES} of {len(lines)} lines"
            if len(lines) > OUTPUT_TAIL_LINES else "all of it")
    stderr = _COLOURS.sub("", result.stderr or "").strip() or "(nothing)"
    return (f"--- stdout, {kept} ---\n{shown}\n"
            f"--- stderr ---\n{stderr}")


def provisioned(box_dir):
    """Provision the box in *box_dir* (create-templates, then provision),
    yield its config, and deprovision it: :func:`provisioned_box`'s body.

    A setup step that fails is deprovisioned too, before the failure is
    raised. Left half-built, a box keeps its VMs and its networks, and
    every later box that declares the same subnet is refused for them.
    """
    conf_path = os.path.join(box_dir, "conf.yml")
    config = parse_box_config(box_dir)

    # --- setup ---
    # A pinned base image the mirror has since deleted (Rocky drops a point
    # release's images once it is superseded) otherwise surfaces as a
    # download failure deep inside create-templates. Probe the URLs first
    # and name the dead one. Only "gone" (404/410) stops the box here: a
    # probe that times out is weaker evidence than a failed download, so an
    # unreachable mirror is left to create-templates, whose failure then
    # carries what the probe saw.
    image_checks = image_checker.check_refs(
        image_checker.collect_image_refs(config, conf_path))
    gone = [
        image_checker.describe_dead(ref, status)
        for ref, status in image_checks if status.state == image_checker.GONE
    ]
    if gone:
        # still a failure, not a skip, for the reason given below
        pytest.fail("\n".join(gone))
    suspect = "".join(
        f"\nbase-image pre-check: {image_checker.describe_dead(ref, status)}"
        for ref, status in image_checks if status.state in image_checker.DEAD
    )

    def boxman(arguments):
        return _run(f"boxman --conf {conf_path} {arguments}", warn=True)

    for step, more in (("create-templates", suspect), ("provision", "")):
        result = boxman(f"{step} --force")
        if result.ok:
            continue
        failure = (f"{step} failed for {os.path.basename(box_dir)} "
                   f"(exit {result.return_code})\n{what_it_printed(result)}{more}")
        cleanup = boxman("deprovision")
        # after create-templates nothing of the box was built yet: a
        # deprovision that fails there says nothing
        if step == "provision" and not cleanup.ok:
            failure += (
                f"\n\nand the deprovision after it failed too (exit "
                f"{cleanup.return_code}): what it built may still be there, "
                f"in the way of the boxes after it\n{what_it_printed(cleanup)}")
        # deliberately a failure, not a skip: this job exists to catch exactly
        # this, and skipping leaves CI green after a box has stopped working
        pytest.fail(failure)

    yield config

    # --- teardown ---
    boxman("deprovision")


@pytest.fixture(scope="class")
def provisioned_box(request):
    """Provision a box (create-templates + provision), yield config, then
    deprovision: :func:`provisioned`."""
    yield from provisioned(request.param)


# ---------------------------------------------------------------------------
# What a lab box is for
# ---------------------------------------------------------------------------

#: How long a lab is given, once its box is up, for something to become
#: reachable: a router or a switch in a container is still booting when
#: ``provision`` returns, and a vrnetlab one is a VM of its own.
LAB_WAIT = 300


def guest(config, where, command):
    """One run of *command* on the VM *where* (``<cluster>/<vm>``), whatever
    its exit status: the invoke Result."""
    cluster_name, vm_name = where.split("/")
    vm_cfg = cluster_vms(config, config["clusters"][cluster_name])[vm_name]
    return _run(
        f"ssh -F {get_ssh_config_path(config, cluster_name)} "
        f"-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        f"-o ConnectTimeout=10 "
        f"{get_ssh_host(cluster_name, vm_name, vm_cfg)} {command}", warn=True)


def guest_addresses(config, where):
    """``{nic: [its global IPv4 interfaces]}`` of the VM *where*, for every
    NIC but ``lo``; one with no address has an empty list."""
    links = guest(config, where, "ip -o link show")
    addresses = guest(config, where, "ip -o -4 addr show scope global")
    if not (links.ok and addresses.ok):
        pytest.fail(f"{where}: could not list its NICs: "
                    f"{(links.stderr or addresses.stderr).strip()}")
    nics = {}
    for line in links.stdout.splitlines():
        # "2: enp1s0: <BROADCAST,…> …", or "5: eth0@if6: <…>"
        name = line.split(":")[1].strip().split("@")[0]
        if name != "lo":
            nics[name] = []
    for line in addresses.stdout.splitlines():
        # "2: enp1s0    inet 192.168.10.23/24 brd … scope global …"
        words = line.split()
        nics.setdefault(words[1], []).append(
            ipaddress.ip_interface(words[words.index("inet") + 1]))
    return nics


def answers(config, where, address, within=0):
    """Whether *address* answers a ping from the VM *where*: asked again
    every 5 s until it does, or *within* seconds have gone by."""
    deadline = time.monotonic() + within
    while True:
        if guest(config, where, f"ping -c 1 -W 2 {address}").ok:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(5)


def state_of(config, where):
    """The addresses and the routes of the VM *where*, for a failure."""
    return "\n".join(
        f"{where}$ {command}\n{guest(config, where, command).stdout.rstrip()}"
        for command in ("ip -o -4 addr show scope global", "ip -4 route"))


@dataclasses.dataclass(frozen=True)
class Reaches:
    """From the VM *src*, *dst* answers a ping.

    With *lend*, an address with its prefix: when *src* has no address in
    that network, it is given this one first, on its one NIC that has none.
    That is for a box that puts a NIC of the VM on the lab's segment and
    gives it no address there.
    """

    src: str
    dst: str
    lend: str = ""

    def check(self, box, config):
        if self.lend:
            self._lend(box, config)
        if not answers(config, self.src, self.dst, within=LAB_WAIT):
            pytest.fail(
                f"{box}: {self.src} does not reach {self.dst}: no answer to "
                f"a ping in {LAB_WAIT} s\n{state_of(config, self.src)}")

    def _lend(self, box, config):
        lent = ipaddress.ip_interface(self.lend)
        nics = guest_addresses(config, self.src)
        if any(have.ip in lent.network
               for addresses in nics.values() for have in addresses):
            return
        bare = sorted(nic for nic, addresses in nics.items() if not addresses)
        if len(bare) != 1:
            pytest.fail(
                f"{box}: {self.src} has no address in {lent.network}, and "
                f"which NIC is on that network cannot be told: it has "
                f"{len(bare)} with no address ({', '.join(bare) or 'none'})")
        given = guest(config, self.src,
                      f"sudo -n ip address replace {self.lend} dev {bare[0]}")
        if not given.ok:
            pytest.fail(f"{box}: {self.src}: could not be given {self.lend} "
                        f"on {bare[0]}: {given.stderr.strip()}")


@dataclasses.dataclass(frozen=True)
class FirstHop:
    """From the VM *src*, the first hop on the way to *dst* is *hop*."""

    src: str
    dst: str
    hop: str

    def check(self, box, config):
        traced = guest(config, self.src,
                       f"traceroute -n -q 1 -w 2 -m 4 {self.dst}")
        # " 1  10.10.1.1  0.412 ms", or " 1  *" for a hop that did not answer
        hops = [words[1] for words in map(str.split, traced.stdout.splitlines())
                if len(words) > 1 and words[0].isdigit()]
        if hops[:1] != [self.hop]:
            pytest.fail(
                f"{box}: from {self.src}, the first hop to {self.dst} is "
                f"{hops[0] if hops else 'nothing'}, not {self.hop}\n"
                f"{traced.stdout.rstrip()}\n{traced.stderr.rstrip()}")


@dataclasses.dataclass(frozen=True)
class Isolated:
    """From the VM *src*, the address the VM *other* has in *subnet* does
    not answer: there is no way from one to the other but the lab."""

    src: str
    other: str
    subnet: str

    def check(self, box, config):
        subnet = ipaddress.ip_network(self.subnet)
        there = [have.ip
                 for addresses in guest_addresses(config, self.other).values()
                 for have in addresses if have.ip in subnet]
        if not there:
            pytest.fail(f"{box}: {self.other} has no address in "
                        f"{self.subnet}: nothing to hold {self.src} to")
        for address in there:
            if answers(config, self.src, address):
                pytest.fail(
                    f"{box}: {self.src} reaches {self.other} at {address}, "
                    f"on {self.subnet}: the two are not kept apart\n"
                    f"{state_of(config, self.src)}")


#: The three ``multi-cluster-routed-via-*`` boxes, which say it in the FRR
#: box's conf.yml ("Verify this"): app1 and app2 reach each other through the
#: router, which is the one hop between them, and not through the two
#: clusters' NAT networks, which are isolated.
ROUTED = (
    Reaches("cluster_1/app1", "10.10.2.10"),
    Reaches("cluster_2/app2", "10.10.1.10"),
    FirstHop("cluster_1/app1", "10.10.2.10", "10.10.1.1"),
    FirstHop("cluster_2/app2", "10.10.1.10", "10.10.2.1"),
    Isolated("cluster_1/app1", "cluster_2/app2", "192.168.20.0/24"),
    Isolated("cluster_2/app2", "cluster_1/app1", "192.168.10.0/24"),
)

#: The three ``hybrid-libvirt-containerlab-*`` boxes: host01's second NIC and
#: the switch are on one segment, and the switch answers there at 192.0.2.1
#: ("so host01 can reach it at L3", "ping 192.0.2.1"). The address is lent
#: because the SR Linux box gives host01 none on that segment, and the other
#: two leave it to the switch's DHCP, which this does not wait for.
SWITCHED = (
    Reaches("cluster_1/host01", "192.0.2.1", lend="192.0.2.10/24"),
)

#: What each lab box is for, in its own words: what its conf.yml and README
#: say can be reached once it is up, and what cannot. The tier holds the box
#: to it within the box's one provision. A box that is not here is not
#: tested for what it is for.
LAB_CLAIMS = {
    "hybrid-libvirt-containerlab-arista-ceos": SWITCHED,
    "hybrid-libvirt-containerlab-cisco-iosvl2": SWITCHED,
    "hybrid-libvirt-containerlab-nokia-srlinux": SWITCHED,
    "multi-cluster-routed-via-ceos": ROUTED,
    "multi-cluster-routed-via-frr": ROUTED,
    "multi-cluster-routed-via-srlinux": ROUTED,
}


def check_lab_claims(box, config):
    """Hold the provisioned *box* to what ``LAB_CLAIMS`` says it is for."""
    claims = LAB_CLAIMS.get(box)
    if claims is None:
        pytest.skip("not a lab box: LAB_CLAIMS has nothing it says can be "
                    "reached")
    for claim in claims:
        claim.check(box, config)


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------

box_dirs = discover_boxes()


@pytest.mark.integration
@pytest.mark.parametrize(
    "provisioned_box",
    box_dirs,
    ids=[os.path.basename(d) for d in box_dirs],
    indirect=True,
)
class TestProvisionBox:
    """Verify every VM in a provisioned box matches its declared config."""

    # -- SSH connectivity ---------------------------------------------------

    def test_ssh_connectivity(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            result = ssh_cmd(ssh_config, host, "echo ok")
            assert "ok" in result.stdout, (
                f"SSH echo failed on {host}: {result.stdout}"
            )

    # -- Clone identity: ssh host keys (#201) -------------------------------

    def test_ssh_host_keys_are_fresh_and_unique(self, provisioned_box):
        """No clone may present its template's ssh host keys.

        virt-clone copies /etc/ssh/ssh_host_* verbatim, so before
        ``clone_ssh_host_keys`` every clone of one template shared its host
        keys: two clones were indistinguishable by key, and root on either
        held the private keys of both. Three things are checked per VM, on the
        running guest rather than on its disk, so a key that sshd would refuse
        still fails the test:

        * every host key is owned by root with mode 0600 -- libguestfs
          uploads preserve the *source* file's ownership, so this is what
          catches a missing ``--chown``;
        * no fingerprint repeats across the VMs of one box;
        * no fingerprint matches the template's, where the template disk can
          be read offline.
        """
        config = provisioned_box
        seen = {}
        template_fingerprints = {}
        checked = 0
        # Freshness needs evidence per vm: every key type compared against
        # its template. A sibling clone is not evidence -- two clones whose
        # keys differ show they differ, not that either is new: one can keep
        # every template key beside a sibling that got fresh ones. Without
        # the comparison the checks below pass for inherited keys too.
        unproven = []

        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            cluster_cfg = config["clusters"][cluster_name]
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)

            result = ssh_cmd(ssh_config, host, HOST_KEY_PROBE)
            lines = [
                line.split() for line in result.stdout.splitlines()
                if line.startswith("KEY ")
            ]
            assert lines, (
                f"no ssh host keys found on {host}; sshd cannot be running "
                f"with a valid host key")
            # the pass installs every type, so a missing one means it did not
            # run -- checking only the keys that happen to exist would let a
            # clone holding a single fresh key pass
            present = sorted(line[1] for line in lines)
            assert present == sorted(SSH_HOST_KEY_TYPES), (
                f"{host}: host key types {present}, expected "
                f"{sorted(SSH_HOST_KEY_TYPES)}")

            base_image = get_base_image(cluster_cfg, vm_cfg)
            if base_image and base_image not in template_fingerprints:
                template_fingerprints[base_image] = (
                    template_host_key_fingerprints(base_image))

            for _marker, key_type, ownership, fingerprint in lines:
                assert ownership == "root:600", (
                    f"{host}: /etc/ssh/ssh_host_{key_type}_key is "
                    f"{ownership}, expected root:600 -- sshd refuses a host "
                    f"key it does not own privately")

                if fingerprint in seen:
                    other_host, other_type = seen[fingerprint]
                    pytest.fail(
                        f"{host} and {other_host} share their {key_type}/"
                        f"{other_type} host key ({fingerprint}): the clones "
                        f"kept their template's keys")
                seen[fingerprint] = (host, key_type)

                template = template_fingerprints.get(base_image, {})
                if key_type in template:
                    assert fingerprint != template[key_type], (
                        f"{host}: its {key_type} host key is still the "
                        f"template's ({fingerprint})")
                checked += 1

            template = template_fingerprints.get(base_image, {})
            if not all(line[1] in template for line in lines):
                unproven.append(host)

        assert checked, "no ssh host keys were checked on any vm"
        if unproven:
            # every assertion above held, but none of them could tell a fresh
            # key from an inherited one on these vms: report that, not a pass
            pytest.skip(
                f"no freshness evidence for {', '.join(unproven)}: the "
                f"template's host keys could not all be read offline "
                f"(virt-cat); uniqueness across the box was checked")

    # -- OS release ---------------------------------------------------------

    def test_os_release(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            cluster_cfg = config["clusters"][cluster_name]
            # Look up each VM's OS individually so multi-template boxes
            # (e.g. hybrid-two-vms-cloudinit) verify each VM against its
            # own template, not all against the first one.
            expected_id = get_os_id_for_vm(config, cluster_cfg, vm_cfg)
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            result = ssh_cmd(ssh_config, host, "cat /etc/os-release")
            assert f"ID={expected_id}" in result.stdout or f'ID="{expected_id}"' in result.stdout, (
                f"Expected ID={expected_id} in /etc/os-release on {host}, "
                f"got:\n{result.stdout}"
            )

    # -- Disks --------------------------------------------------------------

    def test_disks(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            extra_disks = vm_cfg.get("disks", [])
            expected_targets = [d["target"] for d in extra_disks]

            result = ssh_cmd(ssh_config, host, "lsblk -dn -o NAME")
            devices = result.stdout.strip().splitlines()

            # Total block devices = boot disk (vda) + extra disks
            expected_count = 1 + len(extra_disks)
            assert len(devices) >= expected_count, (
                f"Expected at least {expected_count} block devices on {host}, "
                f"found {len(devices)}: {devices}"
            )

            for target in expected_targets:
                assert any(target in dev for dev in devices), (
                    f"Expected disk target {target} on {host}, "
                    f"found: {devices}"
                )

    # -- Network interfaces -------------------------------------------------

    def test_network_interfaces(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            expected_count = len(vm_cfg.get("network_adapters", []))

            # Run ``ip -o link show`` remotely, count non-lo interfaces
            # in Python. Using ``env`` with an absolute PATH so the
            # lookup works even on distros (CentOS 7) where ``/sbin``
            # and ``/usr/sbin`` aren't on the non-root default PATH,
            # without relying on shell-metacharacter survival across
            # SSH's arg-joining (a ``sh -c '...'`` wrapper's single
            # quotes get stripped by the local bash before SSH sees
            # them, silently leaving ``ip`` un-run and stdout empty).
            result = ssh_cmd(
                ssh_config, host,
                "env PATH=/sbin:/usr/sbin:/bin:/usr/bin ip -o link show",
            )
            # Each output line looks like:
            #   "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 ..."
            # Field layout: "<idx>: <name>: <flags> ..."
            non_lo = 0
            for line in result.stdout.splitlines():
                parts = line.split(":", 2)
                if len(parts) >= 2 and parts[1].strip() != "lo":
                    non_lo += 1
            assert non_lo >= expected_count, (
                f"Expected at least {expected_count} NICs on {host}, "
                f"found {non_lo}. Raw output:\n{result.stdout}"
            )

    # -- CPU ----------------------------------------------------------------

    def test_cpu(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            expected = get_expected_vcpus(vm_cfg)

            result = ssh_cmd(ssh_config, host, "nproc")
            actual = int(result.stdout.strip())
            assert actual == expected, (
                f"Expected {expected} vCPUs on {host}, got {actual}"
            )

    # -- Memory -------------------------------------------------------------

    def test_memory(self, provisioned_box):
        config = provisioned_box
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            expected_mb = vm_cfg.get("memory", 0)

            result = ssh_cmd(ssh_config, host, "free -m | awk '/Mem:/{print $2}'")
            actual_mb = int(result.stdout.strip())

            # ``free -m`` reports ``MemTotal`` from ``/proc/meminfo`` —
            # the memory the VM kernel *sees* after subtracting its own
            # reserved regions (text + data + modules + initramfs). On
            # Linux that overhead is typically 10–15% of provisioned
            # size and can hit 17% on heavier kernels. Use the looser of
            # two floors: 20% percentage (scales with VM size) or
            # 256 MB fixed slack (covers small VMs where the fixed
            # kernel footprint is a larger fraction). ``min`` picks the
            # looser bound so neither rule alone over-tightens.
            lower = min(expected_mb * 0.80, expected_mb - 256)
            assert actual_mb >= lower, (
                f"Expected ~{expected_mb} MB RAM on {host}, "
                f"got {actual_mb} MB (< {lower:.0f} MB tolerance floor)"
            )

    # -- Clone identity: hostname (#200) ------------------------------------

    def test_guest_hostname_is_the_declared_one(self, provisioned_box):
        """A clone boots under its hostname: (or VM key), not its template's."""
        vms = vms_or_skip(provisioned_box)
        assert assert_guest_names(provisioned_box) or not any(
            expected_guest_hostname(name, cfg) and not is_direct_boot(cfg)
            for _cluster, name, cfg in vms)

    # -- What a lab box is for ----------------------------------------------

    def test_the_lab_does_what_its_box_says(self, provisioned_box, request):
        """A lab box is up when its VMs are, and it is for what crosses the
        lab: the nine tests above passed on a box whose router nothing could
        reach (``LAB_CLAIMS``)."""
        check_lab_claims(request.node.callspec.id, provisioned_box)

    def test_guest_hostname_survives_a_reboot(self, provisioned_box):
        """Kept last in the class: it reboots every cloned VM.

        On an unsealed template cloud-init runs again at boot; without the
        clone's drop-in and hosts template it would restore the template's
        name. A sealed template never runs it, so both kinds must pass.
        """
        config = provisioned_box
        before = {}
        for cluster_name, vm_name, vm_cfg in vms_or_skip(config):
            if is_direct_boot(vm_cfg):
                continue
            ssh_config = get_ssh_config_path(config, cluster_name)
            host = get_ssh_host(cluster_name, vm_name, vm_cfg)
            before[host] = (ssh_config, ssh_cmd(
                ssh_config, host, BOOT_ID_PROBE).stdout.strip())
            # the connection drops as the guest goes down; its status means
            # nothing, which is why the boot id is compared afterwards
            _run(f"ssh -F {ssh_config} -o StrictHostKeyChecking=no "
                 f"-o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 "
                 f"{host} 'sudo -n systemctl reboot'", warn=True)
        if not before:
            pytest.skip("no cloned VMs in this box")

        time.sleep(15)  # let the guests actually go down before polling
        for host, (ssh_config, boot_id) in before.items():
            after = ssh_cmd(ssh_config, host, BOOT_ID_PROBE).stdout.strip()
            assert after != boot_id, f"{host} did not reboot"

        assert_guest_names(config)
