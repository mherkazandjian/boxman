"""
How a shipped box attaches a containerlab node to a shared bridge.

``shared_networks:`` makes a Linux bridge on the host before the lab is
deployed. In a containerlab link, ``host:<name>`` *creates* a host interface
called ``<name>``, so a link to ``host:<that bridge>`` is refused: "interface
host:bx_inter_b is defined via topology but already exists". The three
``multi-cluster-routed-via-*`` boxes were written that way, and none of them
came up.

What attaches is a ``kind: bridge`` node named like the bridge, and a link to
``<bridge>:<host-side-ifname>``.

The host-side name is the veth end on the bridge, and the host's own network
config must not claim it. A cloud image, and every VM boxman makes with its
default network config, has netplan catch-alls for ``en*`` and ``eth*``.
systemd-networkd adopted ``eth-rtr-a`` through one, and a link it manages
without a bridge of its own is taken off the bridge it was on: the lab
deployed, the box's tests passed, and nothing crossed the router.
"""

from __future__ import annotations

import fnmatch
import glob
import os

import pytest
import yaml
from tests import test_provision_boxes as boxes

from boxman.netlab.shared_bridges import BRIDGE_NAME_RE
from boxman.providers.libvirt.cloudinit_presets import DEFAULT_NETWORK_CONFIG

pytestmark = pytest.mark.unit

#: every config under boxes/, the projects of a multi-project box included
CONFIGS = sorted(
    os.path.relpath(os.path.dirname(path), boxes.BOXES_DIR)
    for path in glob.glob(os.path.join(boxes.BOXES_DIR, "**", "conf.yml"),
                          recursive=True))

ROUTED = ["multi-cluster-routed-via-ceos", "multi-cluster-routed-via-frr",
          "multi-cluster-routed-via-srlinux"]

HYBRID = ["hybrid-libvirt-containerlab-arista-ceos",
          "hybrid-libvirt-containerlab-cisco-iosvl2",
          "hybrid-libvirt-containerlab-nokia-srlinux"]

#: The interface names a host's network config claims for itself when the
#: host is a VM boxman made with its default network config, or a cloud
#: image: the ``match: {name: …}`` of that config's blocks.
CATCH_ALLS = sorted(
    block["match"]["name"]
    for block in yaml.safe_load(DEFAULT_NETWORK_CONFIG)["ethernets"].values())


def adopted_by(ifname: str) -> str | None:
    """The catch-all that claims an interface called *ifname*, if one does."""
    for pattern in CATCH_ALLS:
        if fnmatch.fnmatchcase(ifname, pattern):
            return pattern
    return None


def adopted_host_sides(config: dict) -> list[str]:
    """What is wrong in *config*, a line for each link whose end on a bridge
    has a name the host's network config would claim."""
    return [
        f"the veth `{ifname}` on the bridge {bridge} matches `{pattern}`, a "
        f"catch-all of netplan on a cloud image and on every VM boxman makes "
        f"with its default network config: systemd-networkd adopts the veth "
        f"and takes it off the bridge, so the lab deploys and nothing "
        f"crosses it. Name it otherwise, as `lab-{ifname.split('-')[-1]}`"
        for bridge, ifname in bridge_side(config)
        for pattern in [adopted_by(ifname)] if pattern]


def shared_bridges(config: dict) -> set[str]:
    """Every name a ``shared_networks:`` entry of *config* goes by: its key,
    which a VM's ``network_source`` names, and its ``bridge:``, which is the
    interface on the host."""
    names: set[str] = set()
    for key, entry in (config.get("shared_networks") or {}).items():
        names.add(str(key))
        if isinstance(entry, dict) and entry.get("bridge"):
            names.add(str(entry["bridge"]))
    return names


def lab(config: dict) -> tuple[dict, list]:
    """The nodes and the links of *config*'s containerlab topology."""
    topology = (config.get("containerlab") or {}).get("topology") or {}
    return topology.get("nodes") or {}, topology.get("links") or []


def host_interfaces(link: dict) -> list[str]:
    """The host interfaces *link* has containerlab create: the ``<name>`` of
    a ``host:<name>`` endpoint, or the ``host-interface:`` of a link written
    out as ``type: host``."""
    names = [str(endpoint).partition(":")[2]
             for endpoint in link.get("endpoints") or []
             if str(endpoint).partition(":")[0] == "host"]
    if link.get("type") == "host" and link.get("host-interface"):
        names.append(str(link["host-interface"]))
    return names


def host_links_to_shared_bridges(config: dict) -> list[str]:
    """What is wrong in *config*, a line for each link that reaches a shared
    bridge through ``host:``."""
    shared = shared_bridges(config)
    _nodes, links = lab(config)
    return [
        f"the link {link!r} has containerlab create a host interface called "
        f"{name}, which is a bridge of shared_networks: and is there "
        f"already, so the lab is refused. Declare a node `{name}:` of "
        f"`kind: bridge` and link to `{name}:<host-side-ifname>`"
        for link in links for name in host_interfaces(link) if name in shared]


def bridge_side(config: dict) -> list[tuple[str, str]]:
    """``(bridge node, host-side interface)`` of every link end of *config*
    that is on a ``kind: bridge`` node."""
    nodes, links = lab(config)
    bridges = {name for name, node in nodes.items()
               if isinstance(node, dict) and node.get("kind") == "bridge"}
    ends = [str(endpoint).partition(":") for link in links
            for endpoint in link.get("endpoints") or []]
    return [(node, name) for node, _colon, name in ends if node in bridges]


@pytest.fixture
def box(monkeypatch):
    """The config of a box boxman ships, as the box tests render it."""
    def parsed(name: str) -> dict:
        box_dir = os.path.join(boxes.BOXES_DIR, name)
        # parse_box_config() sets it when it is unset, and would leave it set
        monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
        return boxes.parse_box_config(box_dir)
    return parsed


class TestEveryShippedBox:

    def test_there_are_boxes_to_check(self):
        assert len(CONFIGS) >= 27
        assert set(ROUTED) <= set(CONFIGS)

    @pytest.mark.parametrize("name", CONFIGS)
    def test_no_link_reaches_a_shared_bridge_through_host(self, box, name):
        wrong = host_links_to_shared_bridges(box(name))
        assert not wrong, f"boxes/{name}/conf.yml: " + "; ".join(wrong)

    @pytest.mark.parametrize("name", CONFIGS)
    def test_a_bridge_node_is_a_bridge_the_box_makes(self, box, name):
        """containerlab attaches to a ``kind: bridge`` node's bridge and does
        not make it: one boxman does not make either is not there."""
        config = box(name)
        nodes, _links = lab(config)
        made = {str(entry["bridge"])
                for entry in (config.get("shared_networks") or {}).values()}
        bridges = {name for name, node in nodes.items()
                   if isinstance(node, dict) and node.get("kind") == "bridge"}
        assert bridges <= made

    @pytest.mark.parametrize("name", CONFIGS)
    def test_no_veth_on_a_bridge_has_a_name_the_host_would_adopt(
            self, box, name):
        wrong = adopted_host_sides(box(name))
        assert not wrong, f"boxes/{name}/conf.yml: " + "; ".join(wrong)

    @pytest.mark.parametrize("name", CONFIGS)
    def test_the_host_side_of_a_link_to_a_bridge_is_a_name_the_host_can_have(
            self, box, name):
        """At most 15 characters, as the kernel has it, and no other
        interface of the box's by that name."""
        config = box(name)
        ends = bridge_side(config)
        names = [ifname for _bridge, ifname in ends]
        for ifname in names:
            assert BRIDGE_NAME_RE.fullmatch(ifname), (name, ifname)
        assert len(names) == len(set(names)), (name, names)
        assert not set(names) & shared_bridges(config), (name, names)


class TestTheRoutedBoxes:
    """A router between two clusters, on a shared bridge to each."""

    @pytest.mark.parametrize("name", ROUTED)
    def test_the_router_is_on_both_bridges_through_bridge_nodes(self, box, name):
        config = box(name)
        nodes, links = lab(config)
        assert shared_bridges(config) == {"bx_inter_a", "bx_inter_b"}
        assert nodes["bx_inter_a"] == nodes["bx_inter_b"] == {"kind": "bridge"}
        assert bridge_side(config) == [("bx_inter_a", "lab-rtr-a"),
                                       ("bx_inter_b", "lab-rtr-b")]
        assert [link["endpoints"][0].partition(":")[0] for link in links] \
            == ["router", "router"]
        assert host_links_to_shared_bridges(config) == []

    @pytest.mark.parametrize("name", ROUTED)
    def test_nothing_in_it_still_shows_the_old_form(self, name):
        with open(os.path.join(boxes.BOXES_DIR, name, "conf.yml"),
                  encoding="utf-8") as conf:
            text = conf.read()
        assert '"host:bx_inter' not in text
        assert "(host:bx_inter" not in text


class TestTheHybridBoxes:
    """A switch and a VM on one shared bridge."""

    @pytest.mark.parametrize("name", HYBRID)
    def test_the_switch_is_on_the_bridge_through_a_bridge_node(self, box, name):
        config = box(name)
        assert shared_bridges(config) == {"clab_mgmt"}
        assert bridge_side(config) == [("clab_mgmt", "lab-sw1")]
        assert adopted_host_sides(config) == []

    @pytest.mark.parametrize("name", [*HYBRID, *ROUTED])
    def test_nothing_in_it_still_names_a_veth_the_host_would_adopt(self, name):
        with open(os.path.join(boxes.BOXES_DIR, name, "conf.yml"),
                  encoding="utf-8") as conf:
            text = conf.read()
        assert "eth-sw1" not in text and "eth-rtr-" not in text


class TestWhatAHostAdopts:
    """The names are those boxman's own default network config claims."""

    def test_the_catch_alls_are_the_default_network_configs(self):
        assert CATCH_ALLS == ["en*", "eth*"]

    @pytest.mark.parametrize("ifname, pattern", [
        ("eth-rtr-a", "eth*"), ("eth-sw1", "eth*"), ("eth0", "eth*"),
        ("ethernet", "eth*"), ("ens3", "en*"), ("enp7s0", "en*"),
        ("en-sw1", "en*"), ("env", "en*"),
    ])
    def test_a_name_a_catch_all_matches_is_adopted(self, ifname, pattern):
        assert adopted_by(ifname) == pattern

    @pytest.mark.parametrize("ifname", [
        "lab-rtr-a", "lab-sw1", "veth1234", "sw1-eth", "tap-en0", "Eth-sw1",
        "e1-1", "bx_inter_a"])
    def test_any_other_name_is_left_to_the_bridge(self, ifname):
        assert adopted_by(ifname) is None

    def test_a_veth_so_named_is_found_with_its_bridge_and_the_reason(self):
        config = {
            "shared_networks": {"transit": {"bridge": "br-transit"}},
            "containerlab": {"topology": {
                "nodes": {"r1": {"kind": "linux"},
                          "br-transit": {"kind": "bridge"}},
                "links": [{"endpoints": ["r1:eth1", "br-transit:eth-r1"]},
                          {"endpoints": ["r1:eth2", "br-transit:lab-r1"]},
                          {"endpoints": ["r1:eth3", "br-transit:ens-r1"]}]}}}
        first, second = adopted_host_sides(config)
        assert first.startswith(
            "the veth `eth-r1` on the bridge br-transit matches `eth*`, a "
            "catch-all of netplan on a cloud image and on every VM boxman "
            "makes with its default network config: systemd-networkd adopts "
            "the veth and takes it off the bridge")
        assert first.endswith("Name it otherwise, as `lab-r1`")
        assert second.startswith(
            "the veth `ens-r1` on the bridge br-transit matches `en*`")

    def test_an_interface_inside_a_node_may_be_called_eth(self):
        """``r1:eth1`` is in the node's own namespace, not on the host."""
        config = {
            "shared_networks": {"transit": {"bridge": "br-transit"}},
            "containerlab": {"topology": {
                "nodes": {"r1": {"kind": "linux"},
                          "br-transit": {"kind": "bridge"}},
                "links": [{"endpoints": ["r1:eth1", "br-transit:lab-r1"]},
                          {"endpoints": ["r1:eth2", "r2:eth1"]}]}}}
        assert adopted_host_sides(config) == []


class TestTheCheckItself:
    """On configs written here, so that it is known to find what it is for."""

    @staticmethod
    def _config(*links, shared=None, nodes=None) -> dict:
        return {
            "shared_networks": {"transit": {"bridge": "br-transit"}}
            if shared is None else shared,
            "containerlab": {"topology": {
                "nodes": nodes or {"r1": {"kind": "linux"}},
                "links": list(links)}}}

    @pytest.mark.parametrize("endpoint, named", [
        ("host:br-transit", "br-transit"),      # the interface on the host
        ("host:transit", "transit"),            # the entry's key
    ])
    def test_a_host_endpoint_on_a_shared_bridge_is_found(self, endpoint, named):
        link = {"endpoints": ["r1:eth1", endpoint]}
        (wrong,) = host_links_to_shared_bridges(self._config(link))
        assert wrong.startswith(
            f"the link {link!r} has containerlab create a host interface "
            f"called {named}, which is a bridge of shared_networks:")
        assert f"link to `{named}:<host-side-ifname>`" in wrong

    def test_whichever_end_of_the_link_it_is(self):
        link = {"endpoints": ["host:br-transit", "r1:eth1"]}
        assert len(host_links_to_shared_bridges(self._config(link))) == 1

    def test_a_link_written_out_as_type_host_is_found_too(self):
        link = {"type": "host", "endpoint": {"node": "r1", "interface": "eth1"},
                "host-interface": "br-transit"}
        assert len(host_links_to_shared_bridges(self._config(link))) == 1

    def test_each_such_link_is_named(self):
        links = [{"endpoints": ["r1:eth1", "host:br-transit"]},
                 {"endpoints": ["r1:eth2", "r2:eth1"]},
                 {"endpoints": ["r1:eth3", "host:transit"]}]
        wrong = host_links_to_shared_bridges(self._config(*links))
        assert [line.split(" has ")[0] for line in wrong] == [
            f"the link {links[0]!r}", f"the link {links[2]!r}"]

    @pytest.mark.parametrize("link", [
        {"endpoints": ["r1:eth1", "host:r1-tap"]},          # another name
        {"endpoints": ["r1:eth1", "br-transit:eth-r1"]},    # the bridge node
        {"endpoints": ["r1:eth1", "r2:eth1"]},
        {"endpoints": ["r1:host", "r2:br-transit"]},        # not the node
        {"type": "host", "endpoint": {"node": "r1", "interface": "eth1"},
         "host-interface": "r1-tap"},
    ])
    def test_any_other_link_is_left_alone(self, link):
        assert host_links_to_shared_bridges(self._config(link)) == []

    @pytest.mark.parametrize("config", [
        {}, {"containerlab": None}, {"containerlab": {"topology": None}},
        {"shared_networks": None,
         "containerlab": {"topology": {"links": [
             {"endpoints": ["r1:eth1", "host:br-transit"]}]}}},
    ], ids=["no-lab", "empty-lab", "empty-topology", "no-shared-networks"])
    def test_a_box_with_no_lab_or_no_shared_bridge_has_nothing_wrong(
            self, config):
        assert host_links_to_shared_bridges(config) == []

    def test_the_bridge_side_of_a_link_is_read_from_bridge_nodes_only(self):
        config = self._config(
            {"endpoints": ["r1:eth1", "br-transit:eth-r1"]},
            {"endpoints": ["r1:eth2", "r2:eth1"]},
            nodes={"r1": {"kind": "linux"}, "r2": {"kind": "linux"},
                   "br-transit": {"kind": "bridge"}})
        assert bridge_side(config) == [("br-transit", "eth-r1")]
