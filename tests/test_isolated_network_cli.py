"""
The address-free ``mode: isolated`` network, through ``main()``.

Such a network has no host address, so the host has no route to a guest that
sits only there: no lease, no ARP entry, no address ssh could use. boxman
knows that from the config. It waited for such a VM all the same (600 s on a
first ``up``), then counted its missing ssh key as a failure, so a first
``up`` and every ``update`` of a cluster with an ``admin_pass`` ended in
exit 2, and a static address the guest agent reported for the isolated NIC
went into ``ssh_config`` and had the key copy retried there.

The host here is a fake, answering every command boxman runs; workers run in
this process, in order, so it sees every one. ``time.sleep`` is recorded,
not slept: the waits below are what boxman asked for.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from boxman.manager import BoxmanManager
from conftest import _run_cli, domain_listing
from fakes.shell import Answer

pytestmark = pytest.mark.unit

TEMPLATE = "lab-base"
PRJ = "bprj__iso__bprj"
TX, RX, GW = f"{PRJ}_lab_tx", f"{PRJ}_lab_rx", f"{PRJ}_lab_gw"
TEST = f"{PRJ}__clstr__lab__clstr__test"
OUTSIDE = f"{PRJ}__clstr__lab__clstr__outside"
MGMT = f"{PRJ}__clstr__lab__clstr__mgmt"
#: the host's own subnet, on mgmt: the only addresses it reaches
REACHABLE = "192.168.77."
DEFINITION = "<domain type='kvm'><name>t</name><devices></devices></domain>\n"

#: the review's example: tx and rx on two address-free segments
CONF = """\
project: iso
workspace:
  path: {ws}
provider:
  libvirt:
    use_sudo: false
clusters:
  lab:
    workdir: {ws}/lab
    base_image: lab-base
    admin_user: admin
{admin_pass}    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
      test:
        mode: isolated
        bridge: {{ stp: 'off', delay: '0' }}
      outside:
        mode: isolated
        bridge: {{ stp: 'off', delay: '0' }}
{more_networks}    vms:
      tx:
        hostname: dev-tx
        network_adapters:
          - {{ name: test, network_source: test, mac: '52:54:00:00:00:01' }}
      rx:
        hostname: dev-rx
        network_adapters:
          - {{ name: test, network_source: test, mac: '52:54:00:00:00:02' }}
          - {{ name: outside, network_source: outside, mac: '52:54:00:00:00:03' }}
{gw}"""
#: a nat network the host has an address on; with ``ip.dhcp`` or a static plan
NAT_DHCP = """\
      mgmt:
        mode: nat
        ip:
          address: 192.168.77.1
          netmask: 255.255.255.0
          dhcp:
            range: {start: 192.168.77.2, end: 192.168.77.254}
"""
NAT_STATIC = """\
      mgmt:
        mode: nat
        ip:
          address: 192.168.77.1
          netmask: 255.255.255.0
"""
#: a VM with an adapter on the isolated test segment first, then on mgmt
GW_VM = """\
      gw:
        hostname: dev-gw
        network_adapters:
          - { name: test, network_source: test, mac: '52:54:00:00:00:09' }
          - { name: mgmt, network_source: mgmt, mac: '52:54:00:00:00:0a' }
"""
#: each VM's NICs as domiflist lists them: (source network, mac)
NICS = {
    TX: [(TEST, "52:54:00:00:00:01")],
    RX: [(TEST, "52:54:00:00:00:02"), (OUTSIDE, "52:54:00:00:00:03")],
    GW: [(TEST, "52:54:00:00:00:09"), (MGMT, "52:54:00:00:00:0a")],
}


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


class Host:
    """The fake host: its domains and their states, its networks, and what
    ``domifaddr`` reports for each domain from each source."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.domains: dict[str, str] = {}
        self.networks: dict[str, str] = {}
        #: domain -> source -> [(interface, mac, address)]
        self.addresses: dict[str, dict[str, list[tuple[str, str, str]]]] = {}
        #: the ``user@address`` each ssh-copy-id was run for
        self.copied: list[str] = []

    def answer(self, call):
        argv = call.argv
        prog = os.path.basename(argv[0])
        if prog == "ssh-keygen" and "-f" in argv:
            key = Path(argv[argv.index("-f") + 1])
            key.write_text("a private key\n")
            key.with_name(key.name + ".pub").write_text("ssh-ed25519 AAAA boxman\n")
            return None
        if prog == "sshpass" and "ssh-copy-id" in argv:
            self.copied.append(argv[-1])
            if argv[-1].split("@")[-1].startswith(REACHABLE):
                return None
            return Answer(stderr="ssh: connect to host: No route to host\n",
                          code=1)
        if prog == "ssh" and argv[-1] == "hostname":
            return "a-guest\n"
        if prog == "virt-clone":
            name = next(a.split("=", 1)[1] for a in argv if a.startswith("--name="))
            self.domains[name] = "shut off"
            return None
        if prog == "virsh":
            return self.virsh(argv)
        return None

    def virsh(self, argv):
        words = [w for w in argv[1:] if w != "-c" and not w.startswith("qemu:")]
        sub = next((w for w in words if not w.startswith("-")), "")
        rest = words[words.index(sub) + 1:] if sub else []
        name = next((w for w in rest if not w.startswith("-")), "")
        if sub == "list" and "--with-managed-save" in rest:
            return ""
        if sub == "list":
            listed = {TEMPLATE: "shut off", **self.domains}
            names = sorted(listed)
            if "--all" not in rest:
                names = [n for n in names if listed[n] == "running"]
            if "--name" in rest or "--uuid" in rest:
                return domain_listing(tuple(rest), *names)
            return "".join(f"{line}\n" for line in
                           [" Id   Name   State", "-" * 22]
                           + [f" -    {n}   {listed[n]}" for n in names])
        if sub.startswith("net-"):
            return self.net(sub, rest, name)
        if name == TEMPLATE:
            return {"domstate": "shut off\n", "dumpxml": DEFINITION}.get(sub)
        if name not in self.domains:
            return None
        if sub == "domstate":
            return self.domains[name] + "\n"
        if sub == "start":
            self.domains[name] = "running"
        elif sub in ("destroy", "shutdown"):
            self.domains[name] = "shut off"
        elif sub == "dumpxml":
            return DEFINITION
        elif sub == "domiflist":
            return (" Interface   Type      Source   Model    MAC\n" + "-" * 50 + "\n"
                    + "".join(f" vnet{i}   network   {source}   virtio   {mac}\n"
                              for i, (source, mac) in enumerate(NICS.get(name, ())))
                    + "\n")
        elif sub == "domifaddr":
            source = next(w.split("=", 1)[1] for w in rest
                          if w.startswith("--source="))
            rows = (self.addresses.get(name, {}).get(source, [])
                    if self.domains[name] == "running" else [])
            return (" Name       MAC address          Protocol     Address\n"
                    + "-" * 60 + "\n"
                    + "".join(f" {iface:<10} {mac:<20} ipv4         {address}/24\n"
                              for iface, mac, address in rows))
        return None

    def net(self, sub, rest, name):
        if sub == "net-define":
            xml = Path(name).read_text()
            self.networks[re.search(r"<name>([^<]+)</name>", xml)[1]] = xml
            return None
        if sub == "net-list":
            return "".join(f"{n}\n" for n in sorted(self.networks))
        if name not in self.networks:
            return Answer(stderr=f"error: no network '{name}'", code=1)
        if sub == "net-dumpxml":
            return self.networks[name]
        if sub == "net-info":
            return (f"Name: {name}\nActive: yes\nPersistent: yes\n"
                    f"Autostart: yes\nBridge: virbr0\n")
        if sub == "net-undefine":
            del self.networks[name]
        return None


class Lab:
    """The project, its host, and boxman run on it through ``main()``."""

    def __init__(self, tmp_path: Path, fake_shell, captured_logs) -> None:
        self.tmp, self.logs, self.shell = tmp_path, captured_logs, fake_shell
        self.ws = tmp_path / "ws"
        self.host = Host(self.ws)
        self.conf = tmp_path / "conf.yml"
        (tmp_path / "boxman.yml").write_text("runtime: local\n")
        fake_shell.on(when=lambda call: True, does=self.host.answer)
        self.slept: list[float] = []
        self.write()

    def write(self, admin_pass: bool = True, more_networks: str = "",
              gw: str = "") -> None:
        self.conf.write_text(CONF.format(
            ws=self.ws, more_networks=more_networks, gw=gw,
            admin_pass="    admin_pass: secret\n" if admin_pass else ""))

    def boxman(self, *argv: str) -> int:
        self.logs.clear()
        self.slept.clear()
        return _run_cli(["--boxman-conf", str(self.tmp / "boxman.yml"),
                         "--conf", str(self.conf), *argv])

    def said(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.logs.records if r.levelno == level]

    @property
    def ssh_config(self) -> str:
        return (self.ws / "ssh_config").read_text()


@pytest.fixture
def lab(tmp_path, monkeypatch, fake_shell, captured_logs) -> Lab:
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _in_process)
    monkeypatch.setattr("boxman.manager_parts.vms.Queue", queue.Queue)
    monkeypatch.chdir(tmp_path)
    made = Lab(tmp_path, fake_shell, captured_logs)
    monkeypatch.setattr("time.sleep", made.slept.append)
    return made


STATUS = 25
#: what connect_info says of tx and of rx, in place of their ssh lines
NO_ROUTE = ("  connect via ssh: not from this host, every adapter is on a "
            "mode: isolated network, which the host has no address on")
#: tx's network as it is live before a recreate makes it isolated
TEST_AS_NAT = (f"<network><name>{TEST}</name><forward mode='nat'/>"
               "<bridge name='virbr5' stp='off' delay='0'/>"
               "<mac address='52:54:00:0a:0b:0c'/>"
               "<ip address='192.168.100.1' netmask='255.255.255.0'/></network>")


def _about_addresses(lines: list[str]) -> list[str]:
    return [line for line in lines if "ip address" in line.lower()]


class TestAVmTheHostHasNoRouteTo:
    """tx and rx: every adapter of theirs is on an isolated network. No
    address of theirs is waited for, no key is added, ``ssh_config`` has no
    entry for them, and connect_info says why, once each."""

    @pytest.mark.parametrize("admin_pass", [True, False],
                             ids=["admin-pass", "no-admin-pass"])
    def test_a_first_up_does_not_wait_for_them_or_fail_on_them(
            self, lab, admin_pass):
        lab.write(admin_pass=admin_pass)

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert lab.slept == []
        assert lab.host.copied == []
        assert lab.ssh_config == ""
        assert _about_addresses(lab.said(logging.WARNING)) == []
        assert lab.said(STATUS).count(NO_ROUTE) == 2

    @pytest.mark.parametrize("state", ["running", "shut off"])
    def test_up_on_a_project_that_is_there_does_not_wait_or_warn(
            self, lab, state):
        lab.host.domains = {TX: state, RX: state}

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert lab.host.domains == {TX: "running", RX: "running"}
        assert lab.slept == []
        assert _about_addresses(lab.said(logging.WARNING)) == []
        assert lab.said(STATUS).count(NO_ROUTE) == 2

    def test_update_with_nothing_to_change_exits_0_every_time(self, lab):
        lab.host.domains = {TX: "running", RX: "running"}

        for _ in range(2):
            assert lab.boxman("update", "-y") == 0, lab.said(logging.ERROR)

        assert lab.host.copied == []
        assert lab.said(STATUS).count(NO_ROUTE) == 2

    def test_a_recreate_that_makes_their_network_isolated_does_not_wait(
            self, lab):
        lab.host.domains = {TX: "running", RX: "running"}
        lab.host.networks[TEST] = TEST_AS_NAT

        assert lab.boxman("up", "--recreate-networks", "-y") == 0, \
            lab.said(logging.ERROR)

        assert "<forward" not in lab.host.networks[TEST]
        assert lab.slept == []

    @pytest.mark.parametrize("verb", [("up",), ("update", "-y")],
                             ids=["up", "update"])
    def test_an_address_their_guest_agent_reports_is_not_used(
            self, lab, verb):
        """A static address on an isolated NIC, which only the agent
        reports: the host has no route to it, so it is neither written to
        ``ssh_config`` nor given the key."""
        lab.host.addresses = {
            TX: {"agent": [("eth0", "52:54:00:00:00:01", "10.9.9.2")]},
            RX: {"agent": [("eth0", "52:54:00:00:00:02", "10.9.9.3")]}}
        if verb[0] == "update":
            lab.host.domains = {TX: "running", RX: "running"}

        assert lab.boxman(*verb) == 0, lab.said(logging.ERROR)

        assert "10.9.9." not in lab.ssh_config
        assert lab.host.copied == []


#: what gw's guest agent reports: the isolated NIC first, as it may
GW_ADDRESSES = {"agent": [("eth0", "52:54:00:00:00:09", "10.9.9.9"),
                          ("eth1", "52:54:00:00:00:0a", "192.168.77.50")]}


class TestAVmWithAnAdapterTheHostCanReach:
    """gw: an adapter on the isolated test segment first, then one on mgmt,
    a nat network the host has an address on. Its isolated NIC's address is
    never the one boxman reaches it at. With ``ip.dhcp`` on mgmt that was so
    already (#334: the NIC on the DHCP network decides); with a static plan
    boxman took the first address reported, the isolated one."""

    @pytest.mark.parametrize("mgmt", [NAT_STATIC, NAT_DHCP],
                             ids=["static-plan", "dhcp"])
    def test_is_reached_at_its_address_on_that_network(self, lab, mgmt):
        lab.write(more_networks=mgmt, gw=GW_VM)
        lab.host.addresses[GW] = GW_ADDRESSES

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert "Hostname 192.168.77.50\n" in lab.ssh_config
        assert "10.9.9.9" not in lab.ssh_config
        assert lab.host.copied == ["admin@192.168.77.50"]
        assert lab.said(STATUS).count(NO_ROUTE) == 2      # tx and rx

    def test_its_isolated_address_alone_does_not_end_the_wait(self, lab):
        """Until its mgmt NIC has an address, gw has none boxman can
        reach: the wait goes on, and gives up without one."""
        lab.write(more_networks=NAT_STATIC, gw=GW_VM)
        lab.host.addresses[GW] = {"agent": GW_ADDRESSES["agent"][:1]}

        assert lab.boxman("up") == 2

        assert sum(lab.slept) >= 600
        assert "10.9.9.9" not in lab.ssh_config
        assert lab.host.copied == []
        assert lab.said(logging.ERROR)[-1].startswith(
            "provision finished, but ssh key not added to lab/gw: it is "
            "running but has no ip address")


class TestTheVmABareBoxmanSshGoesTo:
    """env.sh's GATEWAYHOST, which ``boxman ssh`` with no name connects to:
    it was the project's first VM, tx, which has no ``ssh_config`` entry."""

    @staticmethod
    def _gatewayhost(lab) -> str:
        env = (lab.ws / "env.sh").read_text()
        return re.search(r"^export GATEWAYHOST=(.*)$", env, re.MULTILINE)[1]

    def test_is_the_first_vm_the_host_can_reach(self, lab):
        lab.write(more_networks=NAT_DHCP, gw=GW_VM)
        lab.host.addresses[GW] = GW_ADDRESSES

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert self._gatewayhost(lab) == "lab_dev-gw"
        assert "Host lab_dev-gw " in lab.ssh_config

    def test_is_the_first_vm_when_the_host_can_reach_none(self, lab):
        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert self._gatewayhost(lab) == "lab_dev-tx"


#: a network of the host's that holds virbr0
DEFAULT_ON_VIRBR0 = ("<network><name>default</name><forward mode='nat'/>"
                     "<bridge name='virbr0' stp='on' delay='0'/>"
                     "<ip address='192.168.122.1' netmask='255.255.255.0'/>"
                     "</network>")
TEST_BLOCK = "      test:\n        mode: isolated\n        bridge: { stp: 'off', delay: '0' }\n"
OUTSIDE_BLOCK = "      outside:\n        mode: isolated\n        bridge: { stp: 'off', delay: '0' }\n"


def _with(lab, *replacements: tuple[str, str]) -> None:
    text = lab.conf.read_text()
    for old, new in replacements:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    lab.conf.write_text(text)


class TestANetworkAFirstUpCannotDefine:
    """A first ``up`` defines the networks through ``define_networks()``,
    which let a ``ValueError`` or a ``RuntimeError`` out of ``main()``: a
    traceback and exit 1, where ``up`` on a project that is there says one
    line and exits 2. Every mode: ``nat`` did the same."""

    @pytest.mark.parametrize("mode", ["isolated", "nat"])
    def test_a_bridge_stp_typo(self, lab, mode):
        _with(lab, (TEST_BLOCK, f"      test:\n        mode: {mode}\n"
                                "        bridge: { stp: enabled, delay: '0' }\n"))

        assert lab.boxman("up") == 2

        assert lab.said(logging.ERROR)[-1] == (
            "network lab/test: bridge stp must be on or off, got 'enabled'")
        assert lab.host.networks == {}
        assert lab.host.domains == {}

    def test_a_bridge_another_network_holds(self, lab):
        lab.host.networks["default"] = DEFAULT_ON_VIRBR0
        _with(lab, (TEST_BLOCK, "      test:\n        mode: isolated\n"
                                "        bridge: { name: virbr0, stp: 'off' }\n"))

        assert lab.boxman("up") == 2

        assert lab.said(logging.ERROR)[-1] == (
            "network lab/test could not be defined: bridge 'virbr0' is "
            "already in use by another active network, cannot define network "
            f"'{TEST}'")
        assert sorted(lab.host.networks) == ["default"]
        assert lab.host.domains == {}

    def test_two_networks_pinned_to_one_bridge(self, lab):
        _with(lab, (TEST_BLOCK, "      test:\n        mode: isolated\n"
                                "        bridge: { name: l2lab0 }\n"),
              (OUTSIDE_BLOCK, "      outside:\n        mode: isolated\n"
                              "        bridge: { name: l2lab0 }\n"))

        assert lab.boxman("up") == 2

        assert lab.said(logging.ERROR)[-1] == (
            f"network lab/outside could not be defined: found 1 conflicts "
            f"for network {OUTSIDE} in project iso")
        assert lab.host.domains == {}



#: test as it is live: forward-less, with an IPv6 host address and no other
TEST_WITH_IPV6 = (f"<network><name>{TEST}</name>"
                  "<bridge name='virbr5' stp='off' delay='0'/>"
                  "<mac address='52:54:00:0a:0b:0c'/>"
                  "<ip family='ipv6' address='fd00:77::1' prefix='64'/>"
                  "</network>")


class TestALiveNetworkWithAnIpv6Address:
    """Its ``<ip>``'s prefix was read as an IPv4 netmask: ``'64' is not a
    valid netmask``, exit 2, with or without ``--recreate-networks``, so
    the flag meant to clear the drift could not. It is drift: a host
    address on a network declared address-free."""

    def test_is_planned_as_a_recreate(self, lab):
        lab.host.domains = {TX: "running", RX: "running"}
        lab.host.networks[TEST] = TEST_WITH_IPV6

        assert lab.boxman("-v", "up") == 0, lab.said(logging.ERROR)

        assert ("network lab/test: host address (<ip> element) True -> "
                "False (needs recreate)") in lab.said(logging.INFO)
        assert lab.host.networks[TEST] == TEST_WITH_IPV6

    def test_is_recreated_with_recreate_networks(self, lab):
        lab.host.domains = {TX: "running", RX: "running"}
        lab.host.networks[TEST] = TEST_WITH_IPV6

        assert lab.boxman("up", "--recreate-networks", "-y") == 0, \
            lab.said(logging.ERROR)

        assert "<ip" not in lab.host.networks[TEST]


#: test with nothing under it but its mode: stp is the mode's default
TEST_BARE = "      test:\n        mode: isolated\n"
#: test as a config that does not set stp defined it before stp defaulted to
#: off for this mode: stp on, as for nat
TEST_STP_ON = (f"<network><name>{TEST}</name>"
               "<bridge name='virbr5' stp='on' delay='0'/>"
               "<mac address='52:54:00:0a:0b:0c'/></network>")


def _stp(xml: str) -> str:
    return ET.fromstring(xml).find("bridge").get("stp")


class TestTheStpOfANetworkAFirstUpDefines:
    """An isolated network's bridge is off spanning tree unless the config
    says otherwise: the host holds no address on it, so it has no reason to
    take part in the guests' spanning tree. It was on, as for ``nat`` and
    ``route``, which keep libvirt's on."""

    def test_is_off_for_an_isolated_network_that_does_not_set_it(self, lab):
        _with(lab, (TEST_BLOCK, TEST_BARE))

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert _stp(lab.host.networks[TEST]) == "off"

    @pytest.mark.parametrize("stp,rendered", [
        ("'on'", "on"), ("true", "on"), ("'off'", "off")])
    def test_is_what_an_isolated_network_sets(self, lab, stp, rendered):
        _with(lab, (TEST_BLOCK, f"      test:\n        mode: isolated\n"
                                f"        bridge: {{ stp: {stp} }}\n"))

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert _stp(lab.host.networks[TEST]) == rendered

    @pytest.mark.parametrize("mode", ["nat", "route"])
    def test_stays_on_for_nat_and_route(self, lab, mode):
        lab.write(more_networks=NAT_DHCP.replace("mode: nat", f"mode: {mode}"))

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert _stp(lab.host.networks[MGMT]) == "on"


class TestAnIsolatedNetworkDefinedWithStpOn:
    """One whose config does not set ``stp``, defined while the default was
    on. The next ``up`` plans the change as drift, structural like any
    ``bridge.stp`` change: it says so, leaves the network as it is and exits
    0. ``--recreate-networks`` applies it."""

    @pytest.fixture
    def lab(self, lab):
        _with(lab, (TEST_BLOCK, TEST_BARE))
        lab.host.domains = {TX: "running", RX: "running"}
        lab.host.networks[TEST] = TEST_STP_ON
        return lab

    def test_is_planned_as_a_recreate(self, lab):
        assert lab.boxman("-v", "up") == 0, lab.said(logging.ERROR)

        assert [line for line in lab.said(logging.INFO)
                if line.startswith("network lab/test:")] == [
            "network lab/test: bridge stp 'on' -> 'off' (needs recreate)"]
        assert [line for line in lab.said(logging.WARNING)
                if line.startswith("network lab/test:")] == [
            "network lab/test: the changes above need the network to be "
            "destroyed and defined again, which libvirt cannot do in place. "
            "Re-run with --recreate-networks to apply them (attached VMs "
            f"that would be restarted: {RX}, {TX})"]
        assert lab.host.networks[TEST] == TEST_STP_ON

    def test_is_recreated_with_recreate_networks(self, lab):
        assert lab.boxman("up", "--recreate-networks", "-y") == 0, \
            lab.said(logging.ERROR)

        assert _stp(lab.host.networks[TEST]) == "off"

    def test_is_left_as_it_is_when_the_config_sets_stp_on(self, lab):
        _with(lab, (TEST_BARE, "      test:\n        mode: isolated\n"
                               "        bridge: { stp: 'on' }\n"))

        assert lab.boxman("-v", "up") == 0, lab.said(logging.ERROR)

        assert not [line for line in lab.said(logging.INFO)
                    + lab.said(logging.WARNING)
                    if line.startswith("network lab/test:")]
        assert lab.host.networks[TEST] == TEST_STP_ON


class TestAKeyAnIsolatedNetworkDoesNotTake:
    """``netmask``, ``forward``, ``dns`` and the like were silently ignored:
    the network was defined, exit 0. In a mode where nothing else is
    configured, one is refused with the others before anything is made."""

    def test_is_refused_by_name(self, lab):
        _with(lab, (TEST_BLOCK,
                    "      test:\n        mode: isolated\n"
                    "        netmask: 255.255.255.0\n        forward: nat\n"
                    "        dns: {enable: 'no'}\n"
                    "        bridge: { stpp: 'off', delay: '0' }\n"))

        assert lab.boxman("up") == 2

        assert lab.said(logging.ERROR)[-1] == (
            f"network {TEST}: mode 'isolated' is address-free (no <forward> "
            f"and no <ip>); remove netmask, forward, dns, bridge.stpp (an "
            f"isolated network takes only bridge.name, bridge.stp, "
            f"bridge.delay and mac)")
        assert lab.host.networks == {}
        assert lab.host.domains == {}

    def test_enable_is_let_through_as_in_every_mode(self, lab):
        _with(lab, (TEST_BLOCK, TEST_BLOCK + "        enable: false\n"))

        assert lab.boxman("up") == 0, lab.said(logging.ERROR)

        assert TEST in lab.host.networks


GONE = f"{PRJ}__clstr__lab__clstr__gone"
#: gone as it is live: no <forward>, with a host address or without one
GONE_XML = (f"<network><name>{GONE}</name>"
            "<bridge name='virbr3' stp='on' delay='0'/>{ip}</network>")


class TestAForwardLessNetworkDroppedFromTheConfig:
    """It is in the projects cache and no longer in the config. #199
    refused to prune it, as one whose live definition "names no forward
    mode". It reads as ``isolated`` now, which never carries boxman's route
    rules, so ``--prune-networks`` removes it, and runs no ``iptables``.
    The project's own networks are ``nat`` here, as on ``main``."""

    @pytest.mark.parametrize("ip", [
        "", "<ip address='192.168.103.1' netmask='255.255.255.0'/>"],
        ids=["no-ip", "with-ip"])
    def test_is_removed_by_prune_networks(self, lab, monkeypatch, ip):
        _with(lab, (TEST_BLOCK, "      test:\n        mode: nat\n"
                                "        ip: { address: 192.168.101.1 }\n"),
              (OUTSIDE_BLOCK, "      outside:\n        mode: nat\n"
                              "        ip: { address: 192.168.102.1 }\n"))
        lab.host.domains = {TX: "running", RX: "running"}
        lab.host.networks[GONE] = GONE_XML.format(ip=ip)
        cache = lab.tmp / "cache" / "projects.json"
        cache.parent.mkdir()
        cache.write_text(json.dumps({"iso": {"runtime": "local", "networks": {
            GONE: {"bridge_name": "virbr3"}}}}))
        monkeypatch.setattr("boxman.config_cache.DEFAULT_CACHE_DIR",
                            str(cache.parent))

        assert lab.boxman("up", "--prune-networks") == 0, \
            lab.said(logging.ERROR)

        assert GONE not in lab.host.networks
        assert GONE not in json.loads(cache.read_text())["iso"]["networks"]
        assert not [call for call in lab.shell.calls
                    if "iptables" in call.command]


class TestUpdateOnAProjectThatIsThere:
    """``update`` reconciles the networks of the clusters whose provider has
    networks (#332): an isolated one in a libvirt cluster like any other."""

    def test_defines_them_bare_and_runs_no_firewall_command(self, lab):
        lab.write(admin_pass=False)
        lab.host.domains = {TX: "running", RX: "running"}

        assert lab.boxman("update", "-y") == 0, lab.said(logging.ERROR)

        for name in (TEST, OUTSIDE):
            root = ET.fromstring(lab.host.networks[name])
            assert [child.tag for child in root] == [
                "name", "uuid", "bridge", "mac"]
        assert not [call for call in lab.shell.calls
                    if "iptables" in call.command]
