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
"""

from __future__ import annotations

import glob
import os

import pytest
from tests import test_provision_boxes as boxes

from boxman.netlab.shared_bridges import BRIDGE_NAME_RE

pytestmark = pytest.mark.unit

#: every config under boxes/, the projects of a multi-project box included
CONFIGS = sorted(
    os.path.relpath(os.path.dirname(path), boxes.BOXES_DIR)
    for path in glob.glob(os.path.join(boxes.BOXES_DIR, "**", "conf.yml"),
                          recursive=True))

ROUTED = ["multi-cluster-routed-via-ceos", "multi-cluster-routed-via-frr",
          "multi-cluster-routed-via-srlinux"]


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
        assert bridge_side(config) == [("bx_inter_a", "eth-rtr-a"),
                                       ("bx_inter_b", "eth-rtr-b")]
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
