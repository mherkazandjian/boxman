"""
A VM cluster's work goes through its own cluster's session.

The manager's default session (``BoxmanManager.provider``) is the session of
the first provider a project's ``provider:`` section names. On a project that
names docker-compose before libvirt, beside a libvirt cluster, that is the
docker-compose session, which manages containers and has none of libvirt's
per-VM methods. Work on the libvirt cluster's VMs that went through it ended
badly: ``provision``, ``up`` and ``update`` were refused the clone, after four
retries; ``pxe-boot`` and ``storage df`` / ``trim`` / ``optimize`` ended in an
``AttributeError`` traceback; destroying a VM removed from the config failed
on one; ``storage compact``, ``snapshot collapse`` and ``update``'s diff ran
virsh with the docker-compose block for a libvirt config; and the libvirt
cluster's networks were never reconciled.

Each test runs one sub-command through ``main()`` on the same project with
its ``provider:`` section in both orders, and the outcome must be the same.
The libvirt block names its own URI, ``qemu:///c4``, so every virsh command
says whose config built it: one built from the docker-compose session's
config connects to libvirt's default, ``qemu:///system``.

Workers run in this process (``_run_parallel``'s contract, in order), so
that the fake shell sees every command they run.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re

import pytest

from boxman.manager import BoxmanManager
from conftest import _run_cli, domain_listing
from fakes.shell import Answer
from test_capabilities import MIXED

#: test_capabilities' mixed project -- libvirt's c1 with vm01 on network
#: mgmt, docker-compose's c2 with one box -- with a URI of its own for libvirt
LIBVIRT_FIRST = MIXED.replace(
    "    use_sudo: false\n", "    use_sudo: false\n    uri: qemu:///c4\n")
#: the same project with docker-compose named first under provider:, which
#: makes its session the default one; c1 is libvirt by its own provider: key
COMPOSE_FIRST = (
    LIBVIRT_FIRST.replace("provider:\n  libvirt:\n",
                          "provider:\n  docker-compose: {}\n  libvirt:\n")
    .replace("  c1:\n    workdir", "  c1:\n    provider: libvirt\n    workdir"))
assert "uri: qemu:///c4" in LIBVIRT_FIRST
assert "docker-compose: {}\n  libvirt:" in COMPOSE_FIRST
assert "  c1:\n    provider: libvirt\n" in COMPOSE_FIRST

URI = "qemu:///c4"
VM = "bprj__pairs__bprj_c1_vm01"
#: a VM of c1 that libvirt has and the config no longer names
GONE = "bprj__pairs__bprj_c1_gone"
MAC = "52:54:00:00:00:01"


@pytest.fixture(params=["libvirt-first", "compose-first"])
def project(request) -> str:
    return {"libvirt-first": LIBVIRT_FIRST,
            "compose-first": COMPOSE_FIRST}[request.param]


def _in_process(self, tasks, op_label="parallel task", max_workers=None,
                on_result=None):
    """``_run_parallel``'s contract, in this process and in order."""
    results, failures = {}, {}
    for label, target, args in tasks:
        try:
            results[label] = target(*args)
        except Exception as exc:
            failures[label] = f"{type(exc).__name__}: {exc}"
            self.logger.error(f"{op_label} failed for {label}: {failures[label]}")
            continue
        if on_result is not None:
            on_result(label, results[label])
    return results, failures


@pytest.fixture(autouse=True)
def workers_here(monkeypatch):
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _in_process)
    # what the workers report back, read in the same process: a
    # multiprocessing queue can still read as empty just after a put
    monkeypatch.setattr("boxman.manager_parts.vms.Queue", queue.Queue)
    # a failed clone is tried five times; the waits between are not the
    # subject
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


def _domain_xml(name: str, disk: str, network: str | None = None) -> str:
    nic = (f"<interface type='network'><mac address='{MAC}'/>"
           f"<source network='{network}'/><model type='virtio'/></interface>"
           if network else "")
    return (
        f"<domain type='kvm'><name>{name}</name>"
        f"<memory unit='KiB'>2097152</memory>"
        f"<currentMemory unit='KiB'>2097152</currentMemory><vcpu>2</vcpu>"
        f"<os><type arch='x86_64'>hvm</type><boot dev='hd'/></os><devices>"
        f"<disk type='file' device='disk'>"
        f"<driver name='qemu' type='qcow2' discard='unmap'/>"
        f"<source file='{disk}'/><target dev='vda' bus='virtio'/></disk>"
        f"{nic}</devices></domain>\n")


class Libvirt:
    """The domains a libvirt host has, and their states, answering virsh."""

    def __init__(self, workdir: str, domains: dict[str, str] | None = None):
        self.workdir = workdir
        self.domains = dict(domains or {})
        #: the domains that hold a managed save, which a start restores
        self.saved: set[str] = set()
        #: the domain XML each ``virsh define`` was given
        self.defined: list[str] = []
        #: domain -> the cloud-init seed ISO in its cdrom drive
        self.seeds: dict[str, str] = {}
        #: network -> the XML it was defined with
        self.networks: dict[str, str] = {}
        #: domain -> the network its one interface is on
        self.nics: dict[str, str] = {}
        self.unplugged: dict[str, str] = {}

    def disk(self, name: str) -> str:
        return os.path.join(self.workdir, f"{name}.qcow2")

    def virsh(self, call):
        words, argv = [], iter(call.argv[1:])
        for word in argv:
            if word == "-c":
                next(argv, None)            # and the URI it names
            elif not word.startswith("--connect"):
                words.append(word)
        sub = next((w for w in words if not w.startswith("-")), "")
        rest = words[words.index(sub) + 1:] if sub else []
        name = next((w for w in rest if not w.startswith("-")), "")
        missing = Answer(stderr=f"error: failed to get domain '{name}'",
                         code=1)
        if sub == "list":
            if "--with-managed-save" in rest:
                names = sorted(self.saved)
            elif "--all" in rest:
                names = sorted(self.domains)
            elif "--inactive" in rest or "--state-shutoff" in rest:
                names = sorted(n for n, s in self.domains.items()
                               if s != "running")
            else:
                names = sorted(n for n, s in self.domains.items()
                               if s == "running")
            if "--name" in rest or "--uuid" in rest:
                return domain_listing(tuple(rest), *names)
            return "".join(
                f"{line}\n" for line in [" Id   Name   State", "-" * 22] + [
                    f" {i}    {n}   {self.domains[n]}"
                    for i, n in enumerate(names, 1)])
        if sub in ("domstate", "domifaddr", "domiflist", "dumpxml", "dominfo", "domblklist", "domfstrim",
                   "start", "shutdown", "resume", "destroy", "undefine") and name not in self.domains:
            return missing
        if sub == "domstate":
            return self.domains[name] + "\n"
        if sub == "domifaddr":
            return (" Name   MAC address          Protocol     Address\n"
                    + "-" * 60 + "\n" + (
                        " vnet0  52:54:00:00:00:01    ipv4         10.77.0.9/24\n"
                        if self.domains[name] == "running" else ""))
        if sub == "dumpxml":
            return _domain_xml(name, self.disk(name), self.nics.get(name))
        if sub == "domiflist":
            return (" Interface   Type      Source   Model    MAC\n" + "-" * 50
                    + "\n" + (f" vnet0       network   {self.nics[name]}   virtio   {MAC}\n"
                            if name in self.nics else "") + "\n")
        if sub == "dominfo":
            return (f"Name: {name}\nState: {self.domains[name]}\n"
                    f"CPU(s): 2\nMax memory: 2097152 KiB\n"
                    f"Used memory: 2097152 KiB\n")
        if sub == "domblklist":
            seed = self.seeds.get(name)
            return (" Type   Device   Target   Source\n" + "-" * 40 + "\n"
                    f" file   disk     vda      {self.disk(name)}\n"
                    + (f" file   cdrom    sda      {seed}\n" if seed else "")
                    + "\n")
        if sub == "detach-device":
            self.unplugged[name] = self.nics.pop(name)
            return "Device detached successfully\n"
        if sub == "attach-device":
            self.nics[name] = self.unplugged.pop(name)
            return "Device attached successfully\n"
        if sub == "change-media" and "--eject" in rest:
            self.seeds.pop(name, None)
            return "Successfully ejected media.\n"
        if sub.startswith("net-"):
            return self._net(sub, rest, name)
        if sub == "define":
            with open(name) as fobj:
                self.defined.append(fobj.read())
            return ""
        if sub == "start":
            self.domains[name] = "running"
            self.saved.discard(name)
            return f"Domain '{name}' started\n"
        if sub == "resume":
            self.domains[name] = "running"
            return f"Domain '{name}' resumed\n"
        if sub == "shutdown":
            # a guest that heeds it, at once
            self.domains[name] = "shut off"
            return f"Domain '{name}' is being shutdown\n"
        if sub == "destroy":
            self.domains[name] = "shut off"
            return ""
        if sub == "undefine":
            del self.domains[name]
            return ""
        return ""

    def _net(self, sub, rest, name):
        if sub == "net-define":
            with open(name) as fobj:
                xml = fobj.read()
            self.networks[re.search(r"<name>([^<]+)</name>", xml)[1]] = xml
            return ""
        if sub == "net-list":
            return "".join(f"{n}\n" for n in sorted(self.networks))
        if sub in ("net-dumpxml", "net-info", "net-start", "net-destroy",
                   "net-undefine", "net-autostart") \
                and name not in self.networks:
            return Answer(stderr=f"error: Network not found: no network with "
                                 f"matching name '{name}'", code=1)
        if sub == "net-dumpxml":
            return self.networks[name]
        if sub == "net-info":
            return (f"Name:           {name}\nActive:         yes\n"
                    f"Persistent:     yes\nAutostart:      yes\n")
        if sub == "net-undefine":
            del self.networks[name]
        return ""


def _run(tmp_path, monkeypatch, project: str, *argv: str) -> int:
    conf, app_conf = tmp_path / "conf.yml", tmp_path / "boxman.yml"
    conf.write_text(project.replace("{ws}", str(tmp_path / "ws")))
    app_conf.write_text("runtime: local\n")
    monkeypatch.chdir(tmp_path)
    return _run_cli(["--conf", str(conf), "--boxman-conf", str(app_conf),
                     *argv])


def _errors(captured_logs) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno >= logging.ERROR]


def _virsh_uris(fake_shell) -> set[str]:
    """The URIs every virsh command that ran connected to."""
    uris = set()
    for call in fake_shell.runs("virsh"):
        argv = call.argv
        uris.add(argv[argv.index("-c") + 1] if "-c" in argv else "(none)")
    return uris


class TestCloning:
    """The VMs of a VM cluster are created by its own session."""

    @pytest.mark.parametrize("verb", ["provision", "up", "update"])
    def test_by_virt_clone_with_the_libvirt_block(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project,
            verb):
        host = Libvirt(str(tmp_path / "ws" / "c1"))
        fake_shell.on("virsh", does=host.virsh)
        # where this test stops: what comes after the clone is not its
        # subject
        fake_shell.on("virt-clone", stderr="the test stops here", code=1)

        assert _run(tmp_path, monkeypatch, project, verb) == 2

        clones = fake_shell.runs("virt-clone")
        assert len(clones) == 5          # tried five times, as ever
        for clone in clones:
            assert f"--name={VM}" in clone.argv
            assert "--original=some-template" in clone.argv
            assert f"--connect={URI}" in clone.argv
        assert _virsh_uris(fake_shell) == {URI}
        errors = _errors(captured_logs)
        assert not any("DockerComposeSession" in line for line in errors)
        assert errors[-1].startswith(
            f"clone failed for 1 {'new ' if verb == 'update' else ''}VM(s) "
            f"({VM}); aborting")


class TestPxeBoot:
    """``pxe-boot`` asks the VM's cluster's session for its boot order."""

    @pytest.mark.parametrize("domain", [VM, "pxe-test01"],
                             ids=["its-vm", "a-domain-it-does-not-name"])
    def test_boots_it_from_the_network(
            self, tmp_path, monkeypatch, fake_shell, project, domain):
        # a domain the config does not name is a VM cluster's all the same:
        # pxe-boot --vm takes a full domain name
        host = Libvirt(str(tmp_path / "ws" / "c1"), {domain: "shut off"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project,
                    "pxe-boot", "--vm", domain) == 0

        assert len(host.defined) == 1
        assert re.findall(r"<boot dev=.(\w+).", host.defined[0]) == [
            "network", "hd"]
        assert host.domains[domain] == "running"
        assert _virsh_uris(fake_shell) == {URI}

    @pytest.mark.parametrize("domain", [VM, "pxe-test01"],
                             ids=["its-vm", "a-domain-it-does-not-name"])
    def test_leaves_a_running_one_running(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project,
            domain):
        """Its cluster's session says it is running, whichever provider
        ``provider:`` names first: its order is set for its next start, it
        is not started, and the line names that session's URI."""
        host = Libvirt(str(tmp_path / "ws" / "c1"), {domain: "running"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project,
                    "pxe-boot", "--vm", domain) == 0

        assert len(host.defined) == 1
        assert re.findall(r"<boot dev=.(\w+).", host.defined[0]) == [
            "network", "hd"]
        assert fake_shell.runs("virsh", "start") == []
        assert _virsh_uris(fake_shell) == {URI}
        said = [record.getMessage() for record in captured_logs.records
                if record.levelno == 25]
        assert said[-1].startswith(
            f"pxe-boot: vm '{domain}' is running and was not restarted: ")
        assert said[-1].endswith(
            f"run 'boxman pxe-boot --vm {domain} --restart'")
        assert fake_shell.runs("virsh", "shutdown") == []

    @pytest.mark.parametrize("domain", [VM, "pxe-test01"],
                             ids=["its-vm", "a-domain-it-does-not-name"])
    def test_restarts_a_running_one_with_restart(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project,
            domain):
        """With --restart, its cluster's session shuts it down and starts
        it, whichever provider ``provider:`` names first: each virsh it
        runs connects to libvirt's URI."""
        host = Libvirt(str(tmp_path / "ws" / "c1"), {domain: "running"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project,
                    "pxe-boot", "--vm", domain, "--restart") == 0

        assert len(host.defined) == 1
        assert re.findall(r"<boot dev=.(\w+).", host.defined[0]) == [
            "network", "hd"]
        assert len(fake_shell.runs("virsh", "shutdown", domain)) == 1
        assert len(fake_shell.runs("virsh", "start", domain)) == 1
        assert host.domains[domain] == "running"
        assert _virsh_uris(fake_shell) == {URI}
        said = [record.getMessage() for record in captured_logs.records
                if record.levelno == 25]
        assert said[-1] == (
            f"pxe-boot: vm '{domain}' set to boot from the network "
            f"([network, hd]) and restarted")

    @pytest.mark.parametrize("restart", [False, True],
                             ids=["left-paused", "restart"])
    def test_a_paused_one_is_not_started(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project,
            restart):
        """A paused VM (``control suspend``) is one a start would not boot,
        whichever provider ``provider:`` names first: without --restart it
        is left paused, with a running VM's advice; with it, its session
        resumes it, shuts it down and starts it, through libvirt's URI."""
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "paused"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project, "pxe-boot", "--vm", VM,
                    *(["--restart"] if restart else [])) == 0

        steps = [word for call in fake_shell.runs("virsh") for word in call.argv
                 if word in ("resume", "shutdown", "start")]
        said = [record.getMessage() for record in captured_logs.records
                if record.levelno == 25]
        assert _virsh_uris(fake_shell) == {URI}
        if restart:
            assert steps == ["resume", "shutdown", "start"]
            assert host.domains[VM] == "running"
            assert said[-1] == (
                f"pxe-boot: vm '{VM}' set to boot from the network "
                f"([network, hd]) and restarted")
        else:
            assert steps == []
            assert host.domains[VM] == "paused"
            assert said[-1].startswith(
                f"pxe-boot: vm '{VM}' is paused and was not restarted: ")

    def test_restores_a_saved_one_before_its_restart(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        """A saved VM (``down``, ``control save``) lists as shut off; a
        start restores it. With --restart its session restores it, shuts it
        down and starts it again, so it boots from the network."""
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "shut off"})
        host.saved.add(VM)
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project,
                    "pxe-boot", "--vm", VM, "--restart") == 0

        steps = [word for call in fake_shell.runs("virsh") for word in call.argv
                 if word in ("resume", "shutdown", "start")]
        assert steps == ["start", "shutdown", "start"]
        assert host.domains[VM] == "running"
        assert host.saved == set()
        assert _virsh_uris(fake_shell) == {URI}


class TestStorage:
    """The storage verbs measure, trim and compact a VM through its own
    cluster's session."""

    @staticmethod
    def _host(tmp_path, state="running") -> Libvirt:
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: state})
        os.makedirs(host.workdir, exist_ok=True)
        with open(host.disk(VM), "w") as fobj:
            fobj.write("qcow2")
        return host

    @staticmethod
    def _qemu_img(fake_shell, host) -> None:
        info = {"virtual-size": 10737418240, "actual-size": 2147483648,
                "format": "qcow2", "filename": host.disk(VM)}
        fake_shell.on("qemu-img", "info", "--backing-chain",
                      stdout=json.dumps([info]))
        fake_shell.on("qemu-img", "info", stdout=json.dumps(info))
        fake_shell.on("qemu-img", "measure",
                      stdout=json.dumps({"required": 1073741824,
                                         "fully-allocated": 10737418240}))

    def test_df_measures_its_disk(self, tmp_path, monkeypatch, fake_shell,
                                  captured_logs, project):
        host = self._host(tmp_path)
        fake_shell.on("virsh", does=host.virsh)
        self._qemu_img(fake_shell, host)

        # the table is logged at INFO
        assert _run(tmp_path, monkeypatch, project, "-v", "storage", "df") == 0

        rows = [record.getMessage() for record in captured_logs.records
                if record.getMessage().startswith(VM)]
        assert len(rows) == 1
        assert rows[0].split()[1:] == [
            f"{VM}.qcow2", "10.0G", "2.0G", "1", "0", "0.0B", "1.0G"]
        assert _virsh_uris(fake_shell) == {URI}

    @pytest.mark.parametrize("verb", ["trim", "optimize"])
    def test_trim_trims_it(self, tmp_path, monkeypatch, fake_shell, project,
                           verb):
        # optimize trims, then compacts: a running VM is left running with
        # --no-shutdown, so its compact is a skip
        host = self._host(tmp_path)
        fake_shell.on("virsh", does=host.virsh)
        self._qemu_img(fake_shell, host)
        extra = ["--no-shutdown"] if verb == "optimize" else []

        assert _run(tmp_path, monkeypatch, project,
                    "storage", verb, *extra) == 0

        fstrim = fake_shell.ran("virsh", "domfstrim")
        assert fstrim.argv[-1] == VM
        assert _virsh_uris(fake_shell) == {URI}

    def test_compact_asks_libvirt_through_the_libvirt_block(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        host = self._host(tmp_path, state="shut off")
        fake_shell.on("virsh", does=host.virsh)
        self._qemu_img(fake_shell, host)

        assert _run(tmp_path, monkeypatch, project,
                    "-v", "storage", "compact", "--dry-run") == 0

        assert fake_shell.runs("virsh", "domstate")
        assert _virsh_uris(fake_shell) == {URI}
        assert any(record.getMessage().startswith(
            f"[dry-run] {VM}: would compact {VM}.qcow2")
            for record in captured_logs.records)


class TestUpdate:
    """``update`` diffs, changes and removes VMs through their cluster's
    session."""

    @pytest.fixture(autouse=True)
    def no_ssh_step(self, monkeypatch):
        """update's last step, its ssh access and connection info, is not
        the subject here"""
        monkeypatch.setattr(BoxmanManager, "setup_ssh_access",
                            lambda self, fresh=(), **_: None)
        monkeypatch.setattr(BoxmanManager, "connect_info", lambda self: None)

    def test_changes_an_existing_vm(self, tmp_path, monkeypatch, fake_shell,
                                    captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        fake_shell.on("virsh", does=host.virsh)
        project = project.replace("        hostname: vm01\n",
                                  "        hostname: vm01\n        memory: 4096\n")

        code = _run(tmp_path, monkeypatch, project, "-v", "update")

        assert code == 0, _errors(captured_logs)
        # a running guest's memory is raised in its persistent definition
        assert len(host.defined) == 1, host.defined
        assert re.search(r"<memory[^>]*>4194304</memory>", host.defined[0])
        assert any(record.getMessage().endswith(
            "memory: 2048M -> 4096M — written to the persistent config; "
            "restart the VM to apply them, or re-run update with --restart")
            for record in captured_logs.records)
        assert _virsh_uris(fake_shell) == {URI}

    def test_ejects_a_new_vms_seed(self, tmp_path, monkeypatch, fake_shell,
                                   captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"))
        fake_shell.on("virsh", does=host.virsh)
        seed = str(tmp_path / "ws" / "c1" / "seed.iso")

        def clone(manager, names):
            # how a VM is cloned is TestCloning's; this one is cloned and
            # booted from its cloud-init seed
            for name in names:
                host.domains[name] = "running"
                host.seeds[name] = seed
        monkeypatch.setattr(BoxmanManager, "_clone_and_configure_new_vms",
                            clone)
        monkeypatch.setattr(BoxmanManager, "wait_for_vm_ips",
                            lambda self, names, max_wait=None: None)

        code = _run(tmp_path, monkeypatch, project, "-v", "update")

        assert code == 0, _errors(captured_logs)
        assert host.seeds == {}
        eject = fake_shell.ran("virsh", "change-media")
        assert eject.argv[eject.argv.index("change-media") + 1:][:2] == [
            VM, "sda"]
        assert _virsh_uris(fake_shell) == {URI}

    def test_destroys_a_vm_removed_from_the_config(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"),
                       {VM: "running", GONE: "shut off"})
        fake_shell.on("virsh", does=host.virsh)
        os.makedirs(host.workdir)
        with open(host.disk(GONE), "w") as fobj:
            fobj.write("qcow2")
        fake_shell.on("qemu-img", "info", "--backing-chain",
                      does=lambda call: json.dumps([{
                          "filename": call.argv[-1], "format": "qcow2",
                          "virtual-size": 1, "actual-size": 1}]))

        code = _run(tmp_path, monkeypatch, project, "-v", "update", "--yes")

        assert code == 0, _errors(captured_logs)
        assert GONE not in host.domains
        assert GONE in fake_shell.ran("virsh", "undefine").argv
        assert not os.path.exists(host.disk(GONE))
        assert _virsh_uris(fake_shell) == {URI}


class TestNetworks:
    """The networks of a VM cluster are reconciled by its own session, and
    those dropped from the config by the session of the clusters with
    networks."""

    @pytest.fixture(autouse=True)
    def no_other_step(self, monkeypatch):
        """up's ssh access, connection info and compose clusters are not
        the subject here"""
        monkeypatch.setattr(BoxmanManager, "setup_ssh_access",
                            lambda self, fresh=(), **_: None)
        monkeypatch.setattr(BoxmanManager, "connect_info", lambda self: None)
        monkeypatch.setattr(BoxmanManager, "_reconcile_compose_clusters",
                            lambda self: "")

    def test_up_defines_them(self, tmp_path, monkeypatch, fake_shell,
                             captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        fake_shell.on("virsh", does=host.virsh)

        code = _run(tmp_path, monkeypatch, project, "up")

        assert code == 0, _errors(captured_logs)
        define = fake_shell.ran("virsh", "net-define")
        assert _virsh_uris(fake_shell) == {URI}, define

    def test_up_prunes_one_dropped_from_the_config(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        fake_shell.on("virsh", does=host.virsh)
        old = "bprj__pairs__bprj__clstr__c1__clstr__old"
        with_old = project.replace(
            "        network: 10.77.0.0/24\n",
            "        network: 10.77.0.0/24\n      old:\n        mode: nat\n"
            "        ip:\n          address: 192.168.78.1\n"
            "          netmask: 255.255.255.0\n")
        assert with_old != project
        assert _run(tmp_path, monkeypatch, with_old, "up") == 0
        fake_shell.calls.clear()

        code = _run(tmp_path, monkeypatch, project, "up", "--prune-networks")

        assert code == 0, _errors(captured_logs)
        assert fake_shell.ran("virsh", "net-undefine").argv[-1] == old
        assert _virsh_uris(fake_shell) == {URI}


    def test_up_reapplies_a_routed_ones_isolation(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        fake_shell.on("virsh", does=host.virsh)
        # defining a routed network reads and adds its iptables rules
        fake_shell.on("iptables")
        checked = []

        def reconcile_isolation(network, check_only=False):
            # the rules themselves are net.py's; whose config is asked is
            # the subject
            checked.append((network.name, network.provider_config.get("uri")))
            return "ok"
        monkeypatch.setattr(
            "boxman.providers.libvirt.net.Network.reconcile_isolation",
            reconcile_isolation)
        routed = project.replace(
            "        network: 10.77.0.0/24\n",
            "        network: 10.77.0.0/24\n        mode: route\n")
        assert routed != project

        code = _run(tmp_path, monkeypatch, routed, "up")

        assert code == 0, _errors(captured_logs)
        assert checked == [("bprj__pairs__bprj__clstr__c1__clstr__mgmt", URI)]

    def test_up_recreates_one_that_changed(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        fake_shell.on("virsh", does=host.virsh)
        mgmt = "bprj__pairs__bprj__clstr__c1__clstr__mgmt"
        assert _run(tmp_path, monkeypatch, project, "up") == 0
        assert mgmt in host.networks
        host.nics[VM] = mgmt            # vm01 is on it
        fake_shell.calls.clear()
        moved = project.replace(
            "        network: 10.77.0.0/24\n",
            "        network: 10.77.0.0/24\n        ip:\n"
            "          address: 192.168.79.1\n"
            "          netmask: 255.255.255.0\n")
        assert moved != project

        code = _run(tmp_path, monkeypatch, moved, "up", "--recreate-networks",
                    "--yes")

        assert code == 0, _errors(captured_logs)
        assert fake_shell.ran("virsh", "net-undefine").argv[-1] == mgmt
        assert "192.168.79.1" in host.networks[mgmt]
        # vm01 is put back on it without a reboot
        assert VM in fake_shell.ran("virsh", "attach-device").argv
        assert host.nics == {VM: mgmt}
        assert _virsh_uris(fake_shell) == {URI}

    def test_a_vm_the_config_does_not_name_is_asked_its_address_by_libvirt(
            self, tmp_path, monkeypatch, fake_shell, project):
        # no sub-command asks it of such a VM today: it is asked here of the
        # manager main() builds for one
        host = Libvirt(str(tmp_path / "ws" / "c1"), {GONE: "running"})
        fake_shell.on("virsh", does=host.virsh)
        asked = []
        monkeypatch.setattr(
            BoxmanManager, "storage_df",
            lambda self, cli_args: asked.append(self._has_its_address(GONE)))

        assert _run(tmp_path, monkeypatch, project, "storage", "df") == 0

        assert asked == [True]
        assert _virsh_uris(fake_shell) == {URI}


class TestAHookedUp:
    """``hooks:`` hands its ``post_up`` tasks the UUIDs of the VMs and
    networks, as the VM cluster's own session reads them."""

    def test_records_what_it_made_and_found(
            self, tmp_path, monkeypatch, fake_shell, project):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "running"})
        (tmp_path / "ws" / "c1").mkdir(parents=True)
        uuid = "0d381ade-3d0e-4868-92f9-acc00ca7595a"
        fake_shell.on(when=lambda call: True)
        fake_shell.on("virsh", does=host.virsh)
        fake_shell.on("virsh", "list", "--uuid", stdout=f"{uuid} {VM}\n")
        fake_shell.on("virsh", "net-uuid", stdout="net-uuid-1\n")

        assert _run(tmp_path, monkeypatch, project + (
            "tasks:\n  note:\n    command: echo noted\n"
            "hooks:\n  post_up: [note]\n"), "up") == 0

        record = json.loads(
            (tmp_path / "ws" / "boxman-up-record.json").read_text())
        net = "bprj__pairs__bprj__clstr__c1__clstr__mgmt"
        assert record["created"] == {"domains": {},
                                     "networks": {net: "net-uuid-1"}}
        assert record["present"] == {"domains": {VM: uuid},
                                     "networks": {net: "net-uuid-1"}}
        assert fake_shell.calls[-1].command.endswith("echo noted")
        assert _virsh_uris(fake_shell) == {URI}


class TestTemplates:
    """A template is checked through the session of a cluster that clones
    from it."""

    def test_one_whose_disk_is_gone_is_rebuilt(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        # the template's domain is registered, its disk file is not there
        host = Libvirt(str(tmp_path / "ws" / "c1"),
                       {"some-template": "shut off"})
        fake_shell.on("virsh", does=host.virsh)
        project += ("templates:\n  tpl:\n    name: some-template\n"
                    "    image:\n      uri: http://example.invalid/i.img\n")
        builds = []

        def build(manager, requested=None, force=False):
            # building one is not the subject: this one fails, which ends
            # the provision there
            builds.append((list(requested), force))
            return list(requested)
        monkeypatch.setattr(BoxmanManager, "_create_templates_impl", build)

        assert _run(tmp_path, monkeypatch, project, "provision") == 2

        assert builds == [(["tpl"], True)]
        assert any(record.getMessage().startswith(
            "template VM 'some-template' is registered with libvirt but its "
            "disk file is missing on the host") for record in captured_logs.records)
        assert _virsh_uris(fake_shell) == {URI}


class TestSnapshotCollapse:

    def test_asks_libvirt_through_the_libvirt_block(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        # vm01 has no snapshot s1: libvirt is asked, and says so
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM: "shut off"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, project, "snapshot", "collapse",
                    "--to", "s1", "--dry-run", "--yes") == 2

        assert f"collapse dry-run failed for {VM}: 's1' is not a usable " \
            "collapse target" in " ".join(_errors(captured_logs))
        assert fake_shell.runs("virsh")
        assert _virsh_uris(fake_shell) == {URI}
