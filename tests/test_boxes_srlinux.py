"""
What a shipped box hands SR Linux: three things known of the image and of the
containerlab the boxes are run with, and no more. It does not check SR
Linux's syntax.

A startup config of CLI lines has no quote character in a comment. sr_cli
reads ``'`` and ``"`` as opening a string even on a ``#`` line, and the string
runs across lines to the next quote of its kind. A ``set`` line in between is
part of the string: it is not run, and nothing reports it. Both boxes'
configs had apostrophes in their comments ("boxman's", "SR Linux's"). In the
routed box one near the top and one near the end had every ``set`` line
between them: the router came up with no address, nothing crossed it, and the
deploy reported success. In the hybrid box the ``set`` lines that give the
switch its address fell between two such strings, by luck.

``set / system ssh-server admin-state enable`` was in both SR Linux boxes'
startup configs. Since SR Linux 24.3 ``ssh-server`` is a list of named
servers (``list ssh-server { key "name"; ... }`` in Nokia's YANG models), so
``admin-state`` is read as a server's name and ``enable`` is a parse error.
SR Linux stops at the first parse error and applies nothing of the file. On
the hybrid box the deploy failed for it. On the routed box nothing was
reported: the line was inside a string. SR Linux's own server, ``ssh-server
mgmt``, is enabled as shipped.

A node ``type:`` with no dash (``ixrd3l``) is what containerlab calls "a
deprecated SR Linux node type name", whose format "will be removed after
January 2026". It knows the dashed names since 0.69.2.
"""

from __future__ import annotations

import dataclasses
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


def is_cli(startup_config: str) -> bool:
    """containerlab's own test: a startup config whose first byte that is not
    white space is ``{`` is JSON, which sr_cli does not read; anything else
    is CLI lines, which it does."""
    return not startup_config.lstrip(" \t\r\n").startswith("{")


#: the characters sr_cli reads as opening a string
QUOTES = "'\""


def quoted_comments(text: str) -> list[tuple[int, str]]:
    """``(line number, line)`` of each comment line of a startup config that
    has a quote character in it."""
    return [(number, line.strip())
            for number, line in enumerate(text.splitlines(), 1)
            if line.lstrip().startswith("#") and set(QUOTES) & set(line)]


@dataclasses.dataclass(frozen=True)
class Swallowed:
    """What a startup config loses to its quote characters."""

    #: ``(line number, line, the line its string opened on)`` of each ``set``
    #: line that starts inside a string
    lines: list[tuple[int, str, int]]
    #: the line a string that is still open at the end opened on
    open_since: int | None


def swallowed(text: str) -> Swallowed:
    """Walk *text* as sr_cli reads it: a quote character opens a string, the
    same character closes it, a string runs across lines, and ``#`` is
    nothing special. A ``set`` line that starts inside a string is part of
    it."""
    quote, since, lost = None, 0, []
    for number, line in enumerate(text.splitlines(), 1):
        if quote and re.match(r"\s*set\b", line):
            lost.append((number, line.strip(), since))
        for char in line:
            if quote is None and char in QUOTES:
                quote, since = char, number
            elif char == quote:
                quote = None
    return Swallowed(lost, since if quote else None)


#: said with what quoted_comments() or swallowed() found
WHY_NO_QUOTES = (
    "sr_cli reads a quote character as opening a string even on a comment "
    "line, and the string runs across lines to the next quote of its kind. A "
    "`set` line in between is part of the string: it is not run, and "
    "nothing reports it")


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


@pytest.fixture
def startup_config(box, handed_over) -> str:
    """The node's startup config, as boxman rendered it."""
    rendered = (Path(boxes.BOXES_DIR, box)
                / handed_over["startup-config"]).read_text()
    assert "{{" not in rendered, "read before boxman rendered it?"
    return rendered


@pytest.fixture
def cli_lines(startup_config) -> str:
    """The same, when it is CLI lines: the text sr_cli reads."""
    if not is_cli(startup_config):
        pytest.skip("a JSON startup config: sr_cli does not read it")
    return startup_config


def _named(box: str, node: str) -> str:
    """How a failure names the node's startup config."""
    source = {(b, n): startup for b, n, startup in NODES}[box, node]
    return f"boxes/{box}/{source}, as rendered"


def test_the_two_srlinux_boxes_are_found():
    assert NODES == [
        ("hybrid-libvirt-containerlab-nokia-srlinux", "sw1",
         "configs/sw1.cfg.j2"),
        ("multi-cluster-routed-via-srlinux", "router",
         "configs/router.cfg.j2"),
    ]


@_nodes(having_a_startup_config=True)
def test_no_comment_of_a_startup_config_has_a_quote_character(
        box, node, cli_lines):
    wrong = quoted_comments(cli_lines)
    assert not wrong, (
        f"{_named(box, node)}, line {wrong[0][0]}: `{wrong[0][1]}`. "
        f"{WHY_NO_QUOTES}. Write the comment without ' or \"")


@_nodes(having_a_startup_config=True)
def test_every_set_line_of_a_startup_config_starts_outside_a_string(
        box, node, cli_lines):
    lost = swallowed(cli_lines)
    lines = cli_lines.splitlines()
    assert re.search(r"^\s*set\b", cli_lines, re.M), "no `set` line?"
    if lost.lines:
        number, line, since = lost.lines[0]
        pytest.fail(
            f"{_named(box, node)}, line {number}: `{line}` starts inside a "
            f"string that opened on line {since} (`{lines[since - 1].strip()}`)"
            f", and so do {len(lost.lines) - 1} more `set` lines. "
            f"{WHY_NO_QUOTES}")
    assert lost.open_since is None, (
        f"{_named(box, node)}: the file ends inside a string that opened on "
        f"line {lost.open_since} (`{lines[lost.open_since - 1].strip()}`). "
        f"{WHY_NO_QUOTES}")


@_nodes(having_a_startup_config=True)
def test_no_startup_config_takes_a_leaf_of_ssh_server_for_a_server(
        box, node, startup_config):
    rendered = startup_config
    assert "set / interface " in rendered, "not a startup config?"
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

    @pytest.mark.parametrize("text, cli", [
        ("set / system name host-name r1\n", True),
        ("\n# a comment\nset / interface ethernet-1/1\n", True),
        ('{"srl_nokia-system:system": {}}', False),
        ('\n\t {\n}', False),
    ])
    def test_a_startup_config_is_json_when_it_starts_with_a_brace(
            self, text, cli):
        assert is_cli(text) is cli


class TestHowSrCliReadsQuotes:
    """quoted_comments() and swallowed(), on text written here."""

    @pytest.mark.parametrize("line", [
        "# Rendered by boxman. boxman's helpers are available.",
        '# the "default" network-instance',
        "    # indented, and it's still a comment",
        "#'",
    ])
    def test_a_quote_character_on_a_comment_line_is_found(self, line):
        assert quoted_comments(f"# first\n{line}\n") == [(2, line.strip())]

    @pytest.mark.parametrize("line", [
        "# no quote character here",
        "# backticks are not quotes: `sr_cli`",
        "#",
        'set / interface ethernet-1/1 description "to-cluster-1"',
        "set / system information contact 'boxman'",
        "",
    ])
    def test_a_quote_on_a_set_line_and_a_plain_comment_are_left_alone(
            self, line):
        assert quoted_comments(f"{line}\n") == []

    @pytest.mark.parametrize("text, lost, open_since", [
        ("# a\nset / a\nset / b description \"x y\"\n#", [], None),
        ("", [], None),
        # a pair of apostrophes on comment lines, and what is between them
        ("# boxman's\nset / a\nset / b\n# SR Linux's\nset / c\n",
         [(2, "set / a", 1), (3, "set / b", 1)], None),
        # one alone runs to the end of the file
        ("set / a\n# it's\nset / b\nset / c\n",
         [(3, "set / b", 2), (4, "set / c", 2)], 2),
        # three: the first two pair up, the third runs to the end
        ("# a's\nset / a\n# b's\nset / b\n# c's\n", [(2, "set / a", 1)], 5),
        # the other kind of quote does not close a string, nor open one in it
        ("# say \"hi\nset / a\n# it's\nset / b\n# done\"\nset / c",
         [(2, "set / a", 1), (4, "set / b", 1)], None),
        ("set / a description \"it's\"\nset / b\n", [], None),
        # a string left open on a set line takes the lines after it
        ("set / a description \"x\nset / b\n  set / c\"\nset / d\n",
         [(2, "set / b", 1), (3, "set / c\"", 1)], None),
        # only a line that starts with set is counted
        ("# it's\n# set / a\nsettings\n# it's\n", [], None),
    ], ids=["none", "empty", "a-pair-on-comment-lines", "one-alone", "three",
            "the-other-kind", "an-apostrophe-in-a-string", "open-on-a-set-line",
            "not-a-set-line"])
    def test_the_set_lines_that_start_inside_a_string(
            self, text, lost, open_since):
        assert swallowed(text) == Swallowed(lost, open_since)
