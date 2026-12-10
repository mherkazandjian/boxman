"""
What the box tier holds a lab box to (``LAB_CLAIMS`` in
``tests/test_provision_boxes.py``), with no hypervisor: that the table says
what the boxes' own configs say, and that each kind of claim fails when the
lab does not do it.

The tier's nine tests check a box's VMs. On a lab box they all passed while
nothing crossed the lab: the router's veths were off their bridges and the
guests had no address towards it.
"""

from __future__ import annotations

import ipaddress
import itertools
import os
from types import SimpleNamespace

import pytest
import yaml
from tests import test_provision_boxes as boxes
from tests.test_provision_boxes import FirstHop, Isolated, Reaches

pytestmark = pytest.mark.unit

ROUTED = ["multi-cluster-routed-via-ceos", "multi-cluster-routed-via-frr",
          "multi-cluster-routed-via-srlinux"]
HYBRID = ["hybrid-libvirt-containerlab-arista-ceos",
          "hybrid-libvirt-containerlab-cisco-iosvl2",
          "hybrid-libvirt-containerlab-nokia-srlinux"]


@pytest.fixture
def box(monkeypatch):
    """The config of a box boxman ships, as the box tests render it."""
    def parsed(name: str) -> dict:
        box_dir = os.path.join(boxes.BOXES_DIR, name)
        # parse_box_config() sets it when it is unset, and would leave it set
        monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
        return boxes.parse_box_config(box_dir)
    return parsed


def _on_a_shared_bridge(config: dict) -> bool:
    """Whether *config* has a lab with a link to a bridge node."""
    topology = (config.get("containerlab") or {}).get("topology") or {}
    bridges = {name for name, node in (topology.get("nodes") or {}).items()
               if isinstance(node, dict) and node.get("kind") == "bridge"}
    return any(str(endpoint).partition(":")[0] in bridges
               for link in topology.get("links") or []
               for endpoint in link.get("endpoints") or [])


def _what_a_routed_box_declares(config: dict) -> set:
    """The claims that follow from a routed box's own config: each VM with
    a static address towards the router reaches every other one's, through
    the gateway its route names, and not at the other's address on its own
    cluster's NAT network."""
    (template,) = config["templates"].values()
    blocks = yaml.safe_load(template["cloudinit_network_config"])["ethernets"]
    by_mac = {block["match"]["macaddress"]: block for block in blocks.values()
              if "macaddress" in block.get("match", {})}
    transit, nat = {}, {}
    for cluster_name, vm_name, vm_cfg in boxes.iter_vms(config):
        where = f"{cluster_name}/{vm_name}"
        for adapter in vm_cfg["network_adapters"]:
            block = by_mac[adapter["mac"]]
            if "addresses" in block:
                (address,) = block["addresses"]
                transit[where] = (ipaddress.ip_interface(address), block["routes"])
        (network,) = config["clusters"][cluster_name]["networks"].values()
        nat[where] = ipaddress.ip_network(
            f"{network['ip']['address']}/{network['ip']['netmask']}",
            strict=False)
    claims = set()
    for src, other in itertools.permutations(sorted(transit), 2):
        there = transit[other][0].ip
        (via,) = [route["via"] for route in transit[src][1]
                  if there in ipaddress.ip_network(route["to"])]
        claims |= {Reaches(src, str(there)), FirstHop(src, str(there), via),
                   Isolated(src, other, str(nat[other]))}
    return claims


class TestTheTable:

    def test_every_lab_box_of_the_tier_is_in_it_and_nothing_else(self, box):
        """A lab box is one whose lab is on a shared bridge. One added
        without a line here would be tested for its VMs alone."""
        tier = [os.path.basename(path) for path in boxes.discover_boxes()]
        labs = sorted(name for name in tier if _on_a_shared_bridge(box(name)))
        assert labs == sorted([*HYBRID, *ROUTED])
        assert sorted(boxes.LAB_CLAIMS) == labs

    @pytest.mark.parametrize("name", [*HYBRID, *ROUTED])
    def test_a_claim_is_about_a_vm_the_box_has(self, box, name):
        config = box(name)
        have = {f"{cluster}/{vm}" for cluster, vm, _cfg in boxes.iter_vms(config)}
        for claim in boxes.LAB_CLAIMS[name]:
            assert claim.src in have
            assert getattr(claim, "other", claim.src) in have

    @pytest.mark.parametrize("name", ROUTED)
    def test_a_routed_boxs_claims_are_what_its_config_declares(self, box, name):
        """Both ways between app1 and app2, the router as the first hop,
        and not by the other cluster's NAT network: twelve addresses and
        subnets, each of them the config's."""
        assert set(boxes.LAB_CLAIMS[name]) == _what_a_routed_box_declares(
            box(name))
        assert len(boxes.LAB_CLAIMS[name]) == 6

    @pytest.mark.parametrize("name", HYBRID)
    def test_a_hybrid_boxs_claim_is_the_address_its_switch_has(self, box, name):
        (claim,) = boxes.LAB_CLAIMS[name]
        assert claim.src == "cluster_1/host01"
        with open(os.path.join(boxes.BOXES_DIR, name, "configs", "sw1.cfg.j2"),
                  encoding="utf-8") as switch:
            configured = switch.read()
        assert f"address {claim.dst}/24" in configured \
            or f"ip address {claim.dst} 255.255.255.0" in configured
        lent = ipaddress.ip_interface(claim.lend)
        assert ipaddress.ip_address(claim.dst) in lent.network
        assert str(lent.ip) != claim.dst
        # host01's second NIC is on the bridge the switch is on
        vm_cfg = box(name)["clusters"]["cluster_1"]["vms"]["host01"]
        assert [adapter["network_source"]
                for adapter in vm_cfg["network_adapters"]][1] == "clab_mgmt"


class _Guests:
    """In place of ``_run``: the VMs of a lab, answering what the checks run
    on them over ssh, and keeping what was run."""

    def __init__(self, nics: dict, reach: set, first_hop: dict | None = None,
                 after: int = 0, sudo_refused: bool = False):
        #: ``{ssh host: {nic: [addresses with their prefix]}}``
        self.nics = nics
        #: ``{(ssh host, address)}`` that answer a ping
        self.reach = reach
        self.first_hop = first_hop or {}
        #: how many pings of a pair fail before it answers
        self.after = after
        self.sudo_refused = sudo_refused
        self.ran: list[str] = []
        self._asked: dict = {}

    def __call__(self, command, warn=False):
        words = command.split()
        assert words[0] == "ssh" and warn
        at = 1
        while words[at] in ("-F", "-o"):
            at += 2
        host, remote = words[at], words[at + 1:]
        self.ran.append(f"{host}$ {' '.join(remote)}")
        return self._answer(host, remote)

    @staticmethod
    def _result(ok=True, stdout="", stderr=""):
        return SimpleNamespace(ok=ok, stdout=stdout, stderr=stderr,
                               return_code=0 if ok else 1)

    def _answer(self, host, remote):
        if remote == ["ip", "-o", "link", "show"]:
            names = ["lo", *self.nics[host]]
            return self._result(stdout="".join(
                f"{index}: {name}: <BROADCAST,UP> mtu 1500 state UP\n"
                for index, name in enumerate(names, 1)))
        if remote[:4] == ["ip", "-o", "-4", "addr"]:
            return self._result(stdout="".join(
                f"2: {nic}    inet {address} brd 0.0.0.0 scope global {nic}\n"
                for nic, addresses in self.nics[host].items()
                for address in addresses))
        if remote == ["ip", "-4", "route"]:
            return self._result(stdout="default via 192.168.10.1 dev enp1s0\n")
        if remote[0] == "ping":
            pair = (host, remote[-1])
            self._asked[pair] = self._asked.get(pair, 0) + 1
            return self._result(
                ok=pair in self.reach and self._asked[pair] > self.after)
        if remote[0] == "traceroute":
            hop = self.first_hop.get((host, remote[-1]), "*")
            return self._result(stdout=(
                f"traceroute to {remote[-1]} ({remote[-1]}), 4 hops max\n"
                f" 1  {hop}  0.412 ms\n 2  {remote[-1]}  0.722 ms\n"))
        if remote[:5] == ["sudo", "-n", "ip", "address", "replace"]:
            if self.sudo_refused:
                return self._result(ok=False, stderr="sudo: a password is required")
            self.nics[host][remote[-1]].append(remote[5])
            return self._result()
        raise AssertionError(f"not a command of the checks: {remote}")

    def pings(self) -> list[str]:
        return [line for line in self.ran if "$ ping " in line]


def _routed_lab(**changes) -> _Guests:
    """A routed box's two VMs, with everything as the box says it is."""
    lab = dict(
        nics={
            "cluster_1_app1": {"enp1s0": ["192.168.10.57/24"],
                               "enp7s0": ["10.10.1.10/24"]},
            "cluster_2_app2": {"enp1s0": ["192.168.20.61/24"],
                               "enp7s0": ["10.10.2.10/24"]}},
        reach={("cluster_1_app1", "10.10.2.10"), ("cluster_2_app2", "10.10.1.10")},
        first_hop={("cluster_1_app1", "10.10.2.10"): "10.10.1.1",
                   ("cluster_2_app2", "10.10.1.10"): "10.10.2.1"})
    lab.update(changes)
    return _Guests(**lab)


@pytest.fixture
def held(monkeypatch, box):
    """Holds a box to its claims with *guests* in place of its VMs. Time is
    a clock that moves when it is slept on."""
    now = [0.0]
    monkeypatch.setattr(boxes.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(boxes.time, "sleep",
                        lambda seconds: now.__setitem__(0, now[0] + seconds))

    def hold(name: str, guests: _Guests, a_lab: bool = True) -> _Guests:
        monkeypatch.setattr(boxes, "_run", guests)
        try:
            boxes.check_lab_claims(name, box(name))
        except pytest.skip.Exception as skipped:
            if a_lab:
                # a skip in there must not skip the test in here
                raise AssertionError(f"nothing was checked: {skipped}") from None
            raise
        return guests
    hold.now = now
    return hold


@pytest.mark.parametrize("name", ROUTED)
class TestARoutedBox:

    def test_that_routes_passes(self, held, name):
        guests = held(name, _routed_lab())
        assert guests.pings() == [
            "cluster_1_app1$ ping -c 1 -W 2 10.10.2.10",
            "cluster_2_app2$ ping -c 1 -W 2 10.10.1.10",
            # and what must not answer: each one's address on its own NAT
            "cluster_1_app1$ ping -c 1 -W 2 192.168.20.61",
            "cluster_2_app2$ ping -c 1 -W 2 192.168.10.57",
        ]
        assert [line for line in guests.ran if "traceroute" in line] == [
            "cluster_1_app1$ traceroute -n -q 1 -w 2 -m 4 10.10.2.10",
            "cluster_2_app2$ traceroute -n -q 1 -w 2 -m 4 10.10.1.10"]

    def test_through_which_nothing_crosses_fails(self, held, name):
        """What the tier did not see: both VMs up, and no way between."""
        with pytest.raises(pytest.fail.Exception) as failed:
            held(name, _routed_lab(reach=set()))
        said = str(failed.value)
        assert said.startswith(
            f"{name}: cluster_1/app1 does not reach 10.10.2.10: no answer to "
            f"a ping in {boxes.LAB_WAIT} s\n")
        assert "cluster_1/app1$ ip -4 route\n" in said
        assert held.now[0] >= boxes.LAB_WAIT

    def test_that_routes_one_way_only_fails(self, held, name):
        with pytest.raises(pytest.fail.Exception,
                           match="cluster_2/app2 does not reach 10.10.1.10"):
            held(name, _routed_lab(reach={("cluster_1_app1", "10.10.2.10")}))

    def test_whose_router_is_still_booting_is_waited_for(self, held, name):
        guests = held(name, _routed_lab(after=7))
        assert guests.pings().count(
            "cluster_1_app1$ ping -c 1 -W 2 10.10.2.10") == 8
        assert 0 < held.now[0] < boxes.LAB_WAIT

    @pytest.mark.parametrize("hop", ["192.168.10.1", "*"])
    def test_whose_first_hop_is_not_the_router_fails(self, held, name, hop):
        lab = _routed_lab()
        lab.first_hop[("cluster_1_app1", "10.10.2.10")] = hop
        with pytest.raises(pytest.fail.Exception) as failed:
            held(name, lab)
        assert str(failed.value).startswith(
            f"{name}: from cluster_1/app1, the first hop to 10.10.2.10 is "
            f"{hop}, not 10.10.1.1\n")

    def test_whose_clusters_reach_each_other_without_the_router_fails(
            self, held, name):
        lab = _routed_lab()
        lab.reach.add(("cluster_1_app1", "192.168.20.61"))
        with pytest.raises(pytest.fail.Exception) as failed:
            held(name, lab)
        assert str(failed.value).startswith(
            f"{name}: cluster_1/app1 reaches cluster_2/app2 at 192.168.20.61, "
            f"on 192.168.20.0/24: the two are not kept apart\n")

    def test_isolation_is_not_passed_on_a_vm_with_no_address_there(
            self, held, name):
        lab = _routed_lab()
        lab.nics["cluster_2_app2"]["enp1s0"] = []
        with pytest.raises(pytest.fail.Exception,
                           match="cluster_2/app2 has no address in "
                                 "192.168.20.0/24: nothing to hold"):
            held(name, lab)


def _switched_lab(lab_nic=(), **changes) -> _Guests:
    """A hybrid box's VM, on its NAT network and on the switch's segment."""
    lab = dict(
        nics={"cluster_1_host01": {"enp1s0": ["192.168.10.44/24"],
                                   "enp7s0": list(lab_nic)}},
        reach={("cluster_1_host01", "192.0.2.1")})
    lab.update(changes)
    return _Guests(**lab)


@pytest.mark.parametrize("name", HYBRID)
class TestAHybridBox:

    def test_whose_vm_has_no_address_on_the_segment_is_lent_one(self, held, name):
        guests = held(name, _switched_lab())
        assert guests.ran[-2:] == [
            "cluster_1_host01$ sudo -n ip address replace 192.0.2.10/24 dev enp7s0",
            "cluster_1_host01$ ping -c 1 -W 2 192.0.2.1"]

    def test_whose_vm_has_one_from_the_switch_keeps_it(self, held, name):
        guests = held(name, _switched_lab(lab_nic=["192.0.2.2/24"]))
        assert not any("sudo" in line for line in guests.ran)
        assert guests.pings() == ["cluster_1_host01$ ping -c 1 -W 2 192.0.2.1"]

    def test_whose_switch_does_not_answer_fails(self, held, name):
        """The veth off the bridge: the segment has the VM alone on it."""
        with pytest.raises(pytest.fail.Exception) as failed:
            held(name, _switched_lab(reach=set()))
        assert str(failed.value).startswith(
            f"{name}: cluster_1/host01 does not reach 192.0.2.1: no answer "
            f"to a ping in {boxes.LAB_WAIT} s\n")

    def test_the_nic_to_lend_to_is_the_one_with_no_address(self, held, name):
        lab = _switched_lab()
        lab.nics["cluster_1_host01"]["enp8s0"] = []
        with pytest.raises(pytest.fail.Exception,
                           match="which NIC is on that network cannot be told: "
                                 "it has 2 with no address \\(enp7s0, enp8s0\\)"):
            held(name, lab)

    def test_an_address_that_cannot_be_lent_fails(self, held, name):
        with pytest.raises(pytest.fail.Exception,
                           match="could not be given 192.0.2.10/24 on enp7s0: "
                                 "sudo: a password is required"):
            held(name, _switched_lab(sudo_refused=True))


class TestABoxThatIsNotALab:

    @pytest.mark.parametrize("name", ["tiny-libvirt-ubuntu-24.04-cloudinit",
                                      "docker-compose-standalone",
                                      "hybrid-libvirt-docker-compose"])
    def test_is_skipped_with_the_reason(self, held, name):
        guests = _Guests(nics={}, reach=set())
        with pytest.raises(pytest.skip.Exception) as skipped:
            held(name, guests, a_lab=False)
        assert str(skipped.value) == (
            "not a lab box: LAB_CLAIMS has nothing it says can be reached")
        assert guests.ran == []

    def test_the_tier_test_asks_by_the_box_it_was_given(self, box, monkeypatch):
        """The id of its parameter is the box's directory."""
        asked = []
        monkeypatch.setattr(boxes, "check_lab_claims",
                            lambda name, config: asked.append((name, config)))
        config = box("multi-cluster-routed-via-frr")
        request = SimpleNamespace(node=SimpleNamespace(callspec=SimpleNamespace(
            id="multi-cluster-routed-via-frr")))
        boxes.TestProvisionBox().test_the_lab_does_what_its_box_says(
            config, request)
        assert asked == [("multi-cluster-routed-via-frr", config)]

    def test_it_runs_before_the_test_that_reboots_the_vms(self):
        tests = [name for name in vars(boxes.TestProvisionBox)
                 if name.startswith("test_")]
        assert tests[-2:] == ["test_the_lab_does_what_its_box_says",
                              "test_guest_hostname_survives_a_reboot"]
