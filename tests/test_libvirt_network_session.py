"""
The libvirt session's network members run as they are, with each ``virsh``
command answered by its words (``fake_shell``).

The manager's reconciliation asks these of a double of the session
(``test_global_network_not_owned.py``), and ``Network``'s own methods are
tested with its executor stood in for (``test_net_reconcile.py``). These
hold the session's bodies: the network each builds, what it asks libvirt,
and what it answers.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from boxman.providers.libvirt.session import LibVirtSession
from fakes.shell import Answer

pytestmark = pytest.mark.usefixtures("private_tempdir")

NAME = "demo-lab"

#: a nat network that pins no bridge, so libvirt is asked which one it is on
INFO = {"mode": "nat",
        "ip": {"address": "10.5.3.1", "netmask": "255.255.255.0"}}

#: what ``virsh net-dumpxml`` prints for the network INFO defines, on virbr7
DEFINED = (
    f"<network><name>{NAME}</name>"
    "<uuid>3f1e7c64-1d4e-4c43-9d7b-0a5f0c1e2d3b</uuid>"
    "<forward mode='nat'/>"
    "<bridge name='virbr7' stp='on' delay='0'/>"
    "<mac address='52:54:00:0a:0b:0c'/>"
    "<ip address='10.5.3.1' netmask='255.255.255.0'/></network>\n")


def _session() -> LibVirtSession:
    return LibVirtSession(config={"provider": {"libvirt": {}}})


def _defined(fake_shell, running: bool) -> None:
    """libvirt with the network NAME defined as DEFINED, running or not:
    ``net-list --all`` lists it, ``net-list`` without ``--all`` only while it
    runs."""
    fake_shell.on("virsh", "net-list", "--all", "--name",
                  stdout=f"{NAME}\n\n")
    fake_shell.on("virsh", "net-list", "--name",
                  stdout=f"{NAME}\n\n" if running else "\n")
    fake_shell.on("virsh", "net-dumpxml", NAME, stdout=DEFINED)


class TestPlanningADefinedNetwork:

    def test_one_that_is_not_running_is_live_drift(self, fake_shell):
        """Its definition is what the config makes, so the content diff
        finds nothing; but a VM wired to it would not start ("network is
        not active"), so the plan says it is not running, and ``live``:
        what the manager acts on to start it."""
        _defined(fake_shell, running=False)

        plan = _session().plan_network(name=NAME, info=INFO)

        assert (plan["action"], plan["inactive"]) == ("live", True)
        assert (plan["structural"], plan["host_ops"], plan["range_ops"]) == (
            [], [], [])


def _virsh(fake_shell, files: dict[str, str] | None = None
           ) -> list[list[str]]:
    """Each command that ran, a ``virsh -c qemu:///system`` call, as the
    subcommand and its words; a file named in *files* as what it held."""
    assert all(call.argv[:3] == ["virsh", "-c", "qemu:///system"]
               for call in fake_shell.calls), fake_shell.commands
    return [[(files or {}).get(word, word) for word in call.argv[3:]]
            for call in fake_shell.calls]


#: what the session asks before it acts: which bridge the network is on
BRIDGE_READS = [["net-list", "--all", "--name"], ["net-dumpxml", NAME]]


def _logged(captured_logs, level: int) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno == level]


class TestStartingANetwork:
    """``start_network``: ``net-start``, then ``net-autostart`` so that it
    comes back after a reboot. A failed call raises nothing: the session
    answers False, or True for a network that started but will not come
    back by itself."""

    def test_it_is_started_then_set_to_autostart(self, fake_shell):
        _defined(fake_shell, running=False)
        fake_shell.on("virsh", "net-start", NAME)
        fake_shell.on("virsh", "net-autostart", NAME)

        assert _session().start_network(name=NAME, info=INFO) is True

        assert _virsh(fake_shell) == BRIDGE_READS + [
            ["net-start", NAME], ["net-autostart", NAME]]

    def test_one_libvirt_does_not_start_is_false_and_not_set_to_autostart(
            self, fake_shell, captured_logs):
        _defined(fake_shell, running=False)
        fake_shell.on("virsh", "net-start", NAME, code=1, stderr=(
            f"error: Failed to start network {NAME}\n"
            "error: internal error: Network is already in use by "
            "interface virbr7\n"))

        assert _session().start_network(name=NAME, info=INFO) is False

        assert _virsh(fake_shell) == BRIDGE_READS + [["net-start", NAME]]
        assert any(
            message.startswith(f"network {NAME}: could not be started")
            and "already in use by interface virbr7" in message
            for message in _logged(captured_logs, logging.ERROR))

    def test_one_started_that_cannot_be_set_to_autostart_is_still_true(
            self, fake_shell, captured_logs):
        _defined(fake_shell, running=False)
        fake_shell.on("virsh", "net-start", NAME)
        fake_shell.on("virsh", "net-autostart", NAME, code=1,
                      stderr="error: failed to mark network as autostarted\n")

        assert _session().start_network(name=NAME, info=INFO) is True

        assert _virsh(fake_shell) == BRIDGE_READS + [
            ["net-start", NAME], ["net-autostart", NAME]]
        assert any(
            message.startswith(
                f"network {NAME}: started, but could not be set to autostart")
            for message in _logged(captured_logs, logging.WARNING))


#: a live plan: the DHCP range moved, and one reservation for another
PLAN = {
    "action": "live",
    "range_ops": [
        ("delete", {"start": "10.5.3.50", "end": "10.5.3.99"}),
        ("add-last", {"start": "10.5.3.100", "end": "10.5.3.199"})],
    "host_ops": [
        ("delete", {"mac": "52:54:00:17:17:01", "ip": "10.5.3.10",
                    "name": "old01"}),
        ("add-last", {"mac": "52:54:00:17:17:02", "ip": "10.5.3.11",
                      "name": "node02"})],
}


def _plan_updates(live: bool) -> list[list[str]]:
    """The ``net-update`` of each operation of PLAN, in order, each with
    the element it hands libvirt in place of its file: a reservation to
    delete is matched by its mac alone."""
    flags = ["--config", "--live"] if live else ["--config"]
    return [
        ["net-update", NAME, "delete", "ip-dhcp-range",
         "<range start='10.5.3.50' end='10.5.3.99'/>", *flags],
        ["net-update", NAME, "add-last", "ip-dhcp-range",
         "<range start='10.5.3.100' end='10.5.3.199'/>", *flags],
        ["net-update", NAME, "delete", "ip-dhcp-host",
         "<host mac='52:54:00:17:17:01'/>", *flags],
        ["net-update", NAME, "add-last", "ip-dhcp-host",
         "<host mac='52:54:00:17:17:02' name='node02' ip='10.5.3.11'/>",
         *flags]]


def _answer_updates(fake_shell, failing: frozenset = frozenset()
                    ) -> dict[str, str]:
    """Answer each ``virsh net-update`` of NAME; one whose ``(command,
    section)`` is in *failing* exits 1. Returns what each file it was
    handed held, by the file's name, read as it ran: the file is gone
    after."""
    files: dict[str, str] = {}

    def update(call):
        _update, _name, command, section, path, *_flags = call.argv[3:]
        files[path] = Path(path).read_text()
        if (command, section) in failing:
            return Answer(stderr=f"error: Failed to update network {NAME}\n"
                                 "error: Requested operation is not valid\n",
                          code=1)
        return None

    fake_shell.on("virsh", "net-update", NAME, does=update)
    return files


#: what the session asks before the updates: whether the network runs
RUNNING_READ = [["net-list", "--name"]]


class TestApplyingALivePlan:
    """``apply_network_live_plan``: one ``net-update`` per operation of the
    plan, the ranges before the reservations, each with ``--config`` and,
    on a running network, ``--live``. A failed one raises nothing: the
    session answers False."""

    @pytest.mark.parametrize("running", [True, False],
                             ids=["running", "stopped"])
    def test_each_range_then_each_reservation_is_updated(
            self, fake_shell, running):
        _defined(fake_shell, running=running)
        files = _answer_updates(fake_shell)

        assert _session().apply_network_live_plan(
            name=NAME, info=INFO, plan=PLAN) is True

        assert _virsh(fake_shell, files) == (
            BRIDGE_READS + RUNNING_READ + _plan_updates(live=running))

    def test_a_failed_range_update_stops_the_rest(
            self, fake_shell, captured_logs):
        """Adding the new range after the old one could not be deleted
        would leave the network two."""
        _defined(fake_shell, running=True)
        files = _answer_updates(
            fake_shell, failing=frozenset({("delete", "ip-dhcp-range")}))

        assert _session().apply_network_live_plan(
            name=NAME, info=INFO, plan=PLAN) is False

        assert _virsh(fake_shell, files) == (
            BRIDGE_READS + RUNNING_READ + _plan_updates(live=True)[:1])
        assert any(
            message.startswith(
                f"network {NAME}: stopping after a failed range delete")
            for message in _logged(captured_logs, logging.ERROR))

    def test_a_failed_reservation_update_leaves_the_others_applied(
            self, fake_shell, captured_logs):
        _defined(fake_shell, running=True)
        files = _answer_updates(
            fake_shell, failing=frozenset({("delete", "ip-dhcp-host")}))

        assert _session().apply_network_live_plan(
            name=NAME, info=INFO, plan=PLAN) is False

        assert _virsh(fake_shell, files) == (
            BRIDGE_READS + RUNNING_READ + _plan_updates(live=True))
        assert any(
            message.startswith(f"network {NAME}: delete ip-dhcp-host failed")
            for message in _logged(captured_logs, logging.ERROR))
