"""
``boxman update --dry-run`` and the shared bridges, through ``main()``.

``update`` brings the bridges of ``shared_networks:`` up before it reconciles
the networks, and did so before it looked at ``--dry-run``: the preview made
the bridges, set them, and wrote the firewall rules. Now it says what the
update would do to them, and asks the host only what any user may.
"""

from __future__ import annotations

import logging
import re

import pytest

from boxman.hostnet import shared_bridges
from fakes.shell import Answer
from test_network_config_first import GOOD, Lab, lab, write_shared  # noqa: F401

pytestmark = pytest.mark.unit

FIREWALL = ("[dry-run] would let bridged traffic through iptables on shared "
            "bridge(s) {}, where the rule is not there yet (not looked up: "
            "that takes root)")


class Links:
    """The host's links, as ``ip`` makes, sets and shows them."""

    def __init__(self, shell, **there: dict) -> None:
        self.now = there
        for words in (("add",), ("set",), ("set", "mtu"), ("show",)):
            shell.on("ip", "link", *words, does=self.answer)
        # what a network on a host bridge asks of it
        for program in ("test", "cat"):
            shell.on(program, does=self.sysfs,
                     when=lambda call: "/sys/class/net/" in call.argv[-1])

    def answer(self, call) -> Answer | str | None:
        words = [w for w in call.argv if w != "-d"]
        assert words[:2] == ["ip", "link"], call.argv
        if words[2] == "add":
            self.now[words[4]] = {"up": False, "mtu": 1500, "stp": False}
            return None
        name = words[4]
        if name not in self.now:
            return Answer(stderr=f'Device "{name}" does not exist.\n', code=1)
        link = self.now[name]
        if words[2] == "show":
            return (f"7: {name}: <BROADCAST,MULTICAST{',UP' * link['up']}> mtu "
                    f"{link['mtu']} qdisc noqueue state DOWN mode DEFAULT\n"
                    f"    link/ether 52:54:00:00:00:01 brd ff:ff:ff:ff:ff:ff "
                    f"promiscuity 0 minmtu 68 maxmtu 65535\n"
                    f"    bridge forward_delay 1500 stp_state "
                    f"{int(link['stp'])} priority 32768\n")
        if words[5:] == ["up"]:
            link["up"] = True
        elif words[5] == "mtu":
            link["mtu"] = int(words[6])
        else:
            assert words[5:8] == ["type", "bridge", "stp_state"], call.argv
            link["stp"] = words[8] == "1"
        return None

    def sysfs(self, call) -> Answer | str | None:
        link = self.now.get(call.argv[-1].split("/")[4])
        if link is None:
            return Answer(code=1)
        return None if call.program == "test" else f"0x{1002 + link['up']}\n"


@pytest.fixture
def nf_call(tmp_path, monkeypatch):
    """``bridge-nf-call-iptables``, as a host with br_netfilter has it."""
    path = tmp_path / "bridge-nf-call-iptables"
    path.write_text("1\n")
    monkeypatch.setattr(shared_bridges, "NF_CALL_IPTABLES", path)
    return path


def _bridge_lines(lab: Lab) -> list[str]:  # noqa: F811
    """What a dry run without ``-v`` says of the shared bridges."""
    return [r.getMessage() for r in lab.logs.records
            if r.levelno > logging.INFO and "bridge" in r.getMessage()
            and r.getMessage().startswith("[dry-run]")]


def _assert_only_read(lab: Lab) -> None:  # noqa: F811
    """No command of the run changes the host, or asks to be root."""
    assert not [c for c in lab.shell.commands if re.search(r"\bsudo\b", c)]
    assert {" ".join(call.argv[:4]) for call in lab.shell.calls
            if call.program not in ("virsh", "test", "cat")
            } <= {"ip -d link show"}
    changing = ("define", "start", "destroy", "create", "attach", "detach",
                "update", "set", "edit", "shutdown", "suspend", "resume")
    assert not [call.argv for call in lab.shell.calls
                if any(word.removeprefix("net-").startswith(changing)
                       for word in call.argv[1:] if not word.startswith("-"))
                and call.program == "virsh"]


@pytest.fixture
def there(lab):  # noqa: F811
    """The project, up, with no shared entry yet."""
    lab.write(GOOD)
    assert lab.boxman("up") == 0, lab.errors()
    return lab


ENTRIES = ("  new:\n    bridge: br-new\n    mtu: 9000\n"
           "  plain:\n    bridge: br-plain\n"
           "  other:\n    bridge: br-other\n    mtu: 9500\n    stp: on\n"
           "  same:\n    bridge: br-same\n    mtu: 1500\n")
BEFORE = {"br-other": {"up": False, "mtu": 1500, "stp": False},
          "br-same": {"up": True, "mtu": 1500, "stp": True}}
AFTER = {"br-new": {"up": True, "mtu": 9000, "stp": False},
         "br-plain": {"up": True, "mtu": 1500, "stp": False},
         "br-other": {"up": True, "mtu": 9500, "stp": True},
         "br-same": {"up": True, "mtu": 1500, "stp": True}}


def _links(lab: Lab) -> Links:  # noqa: F811
    return Links(lab.shell, **{n: dict(link) for n, link in BEFORE.items()})


def test_a_dry_run_makes_and_sets_no_bridge(there):
    links = _links(there)
    write_shared(there, ENTRIES)
    state = there.host.state()

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    assert links.now == BEFORE
    assert there.host.state() == state
    _assert_only_read(there)


def test_it_says_what_the_update_then_does(there):
    links = _links(there)
    write_shared(there, ENTRIES)
    names = "'br-new', 'br-plain', 'br-other', 'br-same'"

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    assert _bridge_lines(there) == [
        "[dry-run] would create shared bridge 'br-new' (stp off, mtu 9000)",
        "[dry-run] would create shared bridge 'br-plain' (stp off)",
        "[dry-run] would set shared bridge 'br-other': up (now down), mtu "
        "9500 (now 1500), stp on (now off)",
        FIREWALL.format(names)]

    assert there.boxman("update", "-y") == 0, there.errors()
    assert links.now == AFTER

    # with all of it done, only the rule nobody looked up is left to say
    assert there.boxman("update", "--dry-run") == 0, there.errors()
    assert _bridge_lines(there) == [FIREWALL.format(names)]


def test_two_entries_of_one_bridge_are_one_bridge(there):
    """Each may set what the other leaves open."""
    links = Links(there.shell)
    write_shared(there, "  a:\n    bridge: br-lab\n    mtu: 9000\n"
                        "  b:\n    bridge: br-lab\n    stp: on\n")

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    assert links.now == {}
    assert _bridge_lines(there) == [
        "[dry-run] would create shared bridge 'br-lab' (stp on, mtu 9000)",
        FIREWALL.format("'br-lab'")]

    assert there.boxman("update", "-y") == 0, there.errors()
    assert links.now == {"br-lab": {"up": True, "mtu": 9000, "stp": True}}


@pytest.mark.parametrize("host, line", [
    ("1\n", "[dry-run] would set the host-wide bridge-nf-call-iptables to 0 "
            "(now 1), for shared bridge(s) 'br-lab' (disable_netfilter)"),
    ("0\n", None),
    (None, "[dry-run] would not set bridge-nf-call-iptables, for shared "
           "bridge(s) 'br-lab' (disable_netfilter): br_netfilter is not "
           "loaded"),
], ids=["set", "off-already", "not-loaded"])
def test_the_host_wide_switch_is_left_alone(there, nf_call, host, line):
    if host is None:
        nf_call.unlink()
    else:
        nf_call.write_text(host)
    Links(there.shell, **{"br-lab": {"up": True, "mtu": 1500, "stp": False}})
    write_shared(there, "  lab1:\n    bridge: br-lab\n"
                        "    disable_netfilter: true\n")

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    _assert_only_read(there)
    assert (nf_call.read_text() if host else None) == host
    assert _bridge_lines(there) == [line] * (line is not None)


@pytest.mark.parametrize("now, line", [
    ({}, "create shared bridge 'br-lab' (stp off)"),
    ({"br-lab": {"up": False, "mtu": 1500, "stp": False}},
     "set shared bridge 'br-lab': up (now down)"),
], ids=["not-there", "down"])
def test_a_network_on_a_bridge_not_up_yet_is_planned(there, now, line):
    """The update makes the bridge first, or brings it up. Planned on the
    host as it is, the network was refused: "create it and bring it up
    before running Boxman"."""
    links = Links(there.shell, **now)
    before = {name: dict(link) for name, link in now.items()}
    write_shared(there, "  lab1:\n    bridge: br-lab\n")
    there.conf.write_text(there.conf.read_text().replace(
        "    vms:\n", "      l2:\n        mode: bridge\n"
                      "        bridge: {name: br-lab}\n    vms:\n", 1))

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    assert links.now == before
    _assert_only_read(there)
    assert _bridge_lines(there)[0] == f"[dry-run] would {line}"
    assert "network c1/l2: not defined yet" in [
        r.getMessage() for r in there.logs.records]

    assert there.boxman("update", "-y") == 0, there.errors()
    assert len(there.host.state()["networks"]) == 2


def test_a_network_on_a_bridge_nobody_makes_is_still_refused(there):
    Links(there.shell)
    write_shared(there, "  lab1:\n    bridge: br-lab\n")
    there.conf.write_text(there.conf.read_text().replace(
        "    vms:\n", "      l2:\n        mode: bridge\n"
                      "        bridge: {name: br-host}\n    vms:\n", 1))

    assert there.boxman("update", "--dry-run") == 2

    assert "Linux bridge 'br-host' does not exist" in there.errors()[0]


def test_a_setting_the_host_does_not_show_is_said_without_it(there):
    """An `ip` whose output is not the one known: nothing is taken for done."""
    there.shell.on("ip", "link", "show", stdout="br-lab\n")
    write_shared(there, "  lab1:\n    bridge: br-lab\n    mtu: 9000\n")

    assert there.boxman("update", "--dry-run") == 0, there.errors()

    assert _bridge_lines(there) == [
        "[dry-run] would set shared bridge 'br-lab': up, mtu 9000",
        FIREWALL.format("'br-lab'")]
