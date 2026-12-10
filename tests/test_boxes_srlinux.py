"""
What a shipped box hands SR Linux: two things known of the image and of the
containerlab the boxes are run with, and no more. It does not check SR
Linux's syntax.

``set / system ssh-server admin-state enable`` was in both SR Linux boxes'
startup configs. Since SR Linux 24.3 ``ssh-server`` is a list of named
servers (``list ssh-server { key "name"; ... }`` in Nokia's YANG models), so
``admin-state`` is read as a server's name and ``enable`` is a parse error.
SR Linux stops at the first parse error and applies nothing of the file. On
the routed box containerlab reported no error: the router came up with no
address, and nothing crossed it. On the hybrid box the deploy failed. SR
Linux's own server, ``ssh-server mgmt``, is enabled as shipped.

A node ``type:`` with no dash (``ixrd3l``) is what containerlab calls "a
deprecated SR Linux node type name", whose format "will be removed after
January 2026". It knows the dashed names since 0.69.2.
"""

from __future__ import annotations

import glob
import os
import re
from pathlib import Path

import pytest
import yaml
from tests import test_provision_boxes as boxes

from boxman.netlab.containerlab import ContainerlabManager
from boxman.utils.jinja_env import create_jinja_env

pytestmark = pytest.mark.unit

#: the two names containerlab has for the kind
SRLINUX_KINDS = ("nokia_srlinux", "srl")

#: A leaf of ``system ssh-server`` set with no server named: the next word
#: after ``ssh-server`` is the leaf, which SR Linux takes for the name. It is
#: anchored at the start of the line, so a comment that quotes one is not one.
BARE_SSH_SERVER = re.compile(
    r"^\s*(?:set\s+)?/?\s*system\s+ssh-server\s+admin-state\b")


def bare_ssh_server_lines(text: str) -> list[tuple[int, str]]:
    """``(line number, line)`` of each line of a startup config that sets
    ``system ssh-server admin-state`` with no server named."""
    return [(number, line.strip())
            for number, line in enumerate(text.splitlines(), 1)
            if BARE_SSH_SERVER.match(line)]


def deprecated_type(name: str) -> bool:
    """containerlab's own rule: a type name with no dash in it."""
    return "-" not in name


def _srlinux_nodes() -> list[tuple[str, str, str | None]]:
    """``(box, node, its startup-config)`` of every SR Linux node under
    boxes/, the startup config as conf.yml writes it."""
    found = []
    before = os.environ.get("BOXMAN_CONF_DIR")
    try:
        for path in sorted(glob.glob(
                os.path.join(boxes.BOXES_DIR, "**", "conf.yml"), recursive=True)):
            box_dir = os.path.dirname(path)
            # parse_box_config() sets it when it is unset, and leaves it set
            os.environ["BOXMAN_CONF_DIR"] = box_dir
            topology = (boxes.parse_box_config(box_dir).get("containerlab")
                        or {}).get("topology") or {}
            for name, node in (topology.get("nodes") or {}).items():
                if isinstance(node, dict) and node.get("kind") in SRLINUX_KINDS:
                    found.append((os.path.relpath(box_dir, boxes.BOXES_DIR),
                                  name, node.get("startup-config")))
    finally:
        if before is None:
            os.environ.pop("BOXMAN_CONF_DIR", None)
        else:
            os.environ["BOXMAN_CONF_DIR"] = before
    return found


NODES = _srlinux_nodes()


def _nodes(having_a_startup_config: bool = False):
    chosen = [(box, node) for box, node, startup in NODES
              if startup or not having_a_startup_config]
    return pytest.mark.parametrize(
        "box, node", chosen, ids=[f"{box}/{node}" for box, node in chosen])


@pytest.fixture
def handed_over(box, node, tmp_path, monkeypatch) -> dict:
    """The node's entry in the topology boxman writes for containerlab,
    rendered as ``boxman netlab deploy`` renders it: its ``startup-config``
    is the rendered file."""
    box_dir = os.path.join(boxes.BOXES_DIR, box)
    monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
    manager = ContainerlabManager(
        lab_config=boxes.parse_box_config(box_dir)["containerlab"],
        workdir=tmp_path, jinja_env=create_jinja_env(str(tmp_path)))
    written = yaml.safe_load(
        manager.render_topology(source_root=box_dir).read_text())
    return written["topology"]["nodes"][node]


def test_the_two_srlinux_boxes_are_found():
    assert NODES == [
        ("hybrid-libvirt-containerlab-nokia-srlinux", "sw1",
         "configs/sw1.cfg.j2"),
        ("multi-cluster-routed-via-srlinux", "router",
         "configs/router.cfg.j2"),
    ]


@_nodes(having_a_startup_config=True)
def test_no_startup_config_takes_a_leaf_of_ssh_server_for_a_server(
        box, node, handed_over):
    rendered = (Path(boxes.BOXES_DIR, box)
                / handed_over["startup-config"]).read_text()
    assert "set / interface " in rendered, "not a startup config?"
    assert "{{" not in rendered, "read before boxman rendered it?"
    wrong = bare_ssh_server_lines(rendered)
    assert not wrong, (
        f"boxes/{box}: the startup config of node {node}, as rendered, line "
        f"{wrong[0][0]}: `{wrong[0][1]}`. Since SR Linux 24.3 `ssh-server` "
        f"is a list of named servers, so `admin-state` is read as a "
        f"server's name and the word after it is a parse error. SR Linux "
        f"stops at the first parse error and applies nothing of the file: "
        f"the node comes up with no address, or the deploy fails. Drop the "
        f"line: SR Linux's own `ssh-server mgmt` is enabled already")


@_nodes()
def test_every_type_is_spelled_with_a_dash(box, node, handed_over):
    kind_type = handed_over.get("type")
    assert kind_type is None or not deprecated_type(kind_type), (
        f"boxes/{box}/conf.yml: node {node} has `type: {kind_type}`. "
        f"containerlab warns of a type with no dash, \"a deprecated SR "
        f"Linux node type name\" whose format \"will be removed after "
        f"January 2026\". Write it with its dashes (ixr-d3l, ixr-h5-64d): "
        f"containerlab knows those since 0.69.2")


class TestTheCheckItself:
    """On text written here, so that it is known to find what it is for."""

    @pytest.mark.parametrize("line", [
        "set / system ssh-server admin-state enable",
        "set /system ssh-server admin-state enable",
        "   set  /  system   ssh-server   admin-state   disable",
        "/ system ssh-server admin-state enable",
        "system ssh-server admin-state enable",
    ])
    def test_the_bare_form_is_found_however_it_is_spaced(self, line):
        assert bare_ssh_server_lines(f"# a config\n{line}\n") == [
            (2, line.strip())]

    @pytest.mark.parametrize("line", [
        "set / system ssh-server mgmt admin-state enable",
        "set / system ssh-server mgmt network-instance mgmt",
        "# set / system ssh-server admin-state enable",
        "#   and `ssh-server` takes a name in this version.",
        "set / system information contact \"system ssh-server admin-state\"",
        "set / system grpc-server mgmt admin-state enable",
        "apt-get install openssh-server",
    ])
    def test_a_named_server_a_comment_and_anything_else_are_left_alone(
            self, line):
        assert bare_ssh_server_lines(f"{line}\n") == []

    def test_each_such_line_is_given_with_its_number(self):
        text = ("set / interface ethernet-1/1 admin-state enable\n"
                "set / system ssh-server admin-state enable\n"
                "#\n"
                "set / system ssh-server admin-state disable\n")
        assert [number for number, _line in bare_ssh_server_lines(text)] == [2, 4]

    @pytest.mark.parametrize("name, deprecated", [
        ("ixrd3l", True), ("ixr6e", True), ("ixrh564d", True),
        ("ixr-d3l", False), ("ixr-6e", False), ("ixr-h5-64d", False),
    ])
    def test_a_type_is_deprecated_when_it_has_no_dash(self, name, deprecated):
        assert deprecated_type(name) is deprecated
