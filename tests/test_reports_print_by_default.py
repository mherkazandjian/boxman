"""
What a command was asked to show is printed by a plain run: a report's rows
and its empty line, a dry run's plan, the outcome. It is logged at
``status``, the default level: ``-v`` and ``-vv`` print it once, and ``-q``
hides it. Logged at ``info``, a plain run printed nothing of it and exited 0.

Each command runs through ``main()``, with the logger's own handler and
formatter, so a line is seen as the user sees it: no level prefix. The
commands boxman would run are answered by ``fake_shell``; one it is given no
answer for fails the test.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import re
import shutil
import socket
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from boxman import config_cache, log
from boxman.manager import BoxmanManager
from boxman.manager_parts import vms as vms_module
from boxman.providers.libvirt.session import LibVirtSession
from boxman.runtime.docker_compose import DockerComposeRuntime
from conftest import _run_cli, in_german, virsh_in_english
from fakes.shell import Answer
from test_import_image_failures import _build_package
from test_libvirt_snapshot import _restoring, _RevertingLibvirt

LEVELS = pytest.mark.parametrize(
    "level", [[], ["-v"], ["-vv"], ["-q"]],
    ids=["default", "verbose", "debug", "quiet"])


class _Stdout:
    """``sys.stdout``, whichever it is when it is written to."""

    def write(self, text: str) -> int:
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


@pytest.fixture
def printed(capsys, monkeypatch, fake_shell) -> Iterator[pytest.CaptureFixture]:
    """
    What boxman prints, stream by stream. Its console handler holds the
    stdout boxman was imported under, which is not this test's: it writes
    to this test's instead. No command is answered: one that is run fails
    the test.
    """
    for handler in log.handlers:
        if type(handler) is logging.StreamHandler:
            monkeypatch.setattr(handler, "stream", _Stdout())
    monkeypatch.delenv("BOXMAN_VERBOSITY", raising=False)
    # set, it turns colour off: a test of colour sets it itself
    monkeypatch.delenv("NO_COLOR", raising=False)
    # main() sets the level it is given, and leaves it so
    previous = log.level
    yield capsys
    log.setLevel(previous)


def _shown(out: str, level: list[str], expected: str) -> None:
    """*expected* is all a plain run prints, and all ``-v`` prints; ``-vv``
    prints it once, among its debug lines; ``-q`` prints nothing."""
    if level == ["-q"]:
        assert out == ""
    elif level == ["-vv"]:
        assert out.count(expected) == 1, out
        rest = out.replace(expected, "", 1).splitlines()
        assert all(line.startswith("[") for line in rest), rest
    else:
        assert out == expected


# ---------------------------------------------------------------------------
# boxman list
# ---------------------------------------------------------------------------

PROJECTS = {"demo": {
    "conf": "{conf}", "runtime": "local",
    "networks": {"bprj__demo__bprj_c1_net1": {
        "ip_address": "192.168.50.1", "bridge_name": "virbr50"}}}}


def _register(tmp_path: Path) -> str:
    """A project in the cache, with one network, as ``provision`` records
    it; the path of its conf."""
    conf = str(tmp_path / "demo" / "conf.yml")
    cache = Path(config_cache.DEFAULT_CACHE_DIR).expanduser()
    cache.mkdir(parents=True)
    (cache / "projects.json").write_text(
        json.dumps(PROJECTS).replace("{conf}", conf))
    return conf


def _listing(conf: str) -> str:
    return ("\n"
            "Registered projects:\n"
            "\n"
            "  demo\n"
            f"    config:  {conf}\n"
            "    runtime: local\n"
            "    networks:\n"
            "      - bprj__demo__bprj_c1_net1\n"
            "          ip: 192.168.50.1  bridge: virbr50\n"
            "\n")


@LEVELS
def test_list_prints_the_projects(tmp_path, printed, level):
    """As ``--pretty`` lays them out, without a prefix; once at ``-v``."""
    conf = _register(tmp_path)

    assert _run_cli(["list", *level]) == 0

    out, err = printed.readouterr()
    _shown(out, level, _listing(conf))
    assert err == ""


@LEVELS
def test_list_says_when_there_is_no_project(printed, level):
    assert _run_cli(["list", *level]) == 0

    out, err = printed.readouterr()
    _shown(out, level, "No projects registered.\n")
    assert err == ""


@pytest.mark.parametrize("terminal,color,coloured", [
    (True, [], True),
    (True, ["--color", "no"], False),
    (False, [], False),
    (False, ["--color", "yes"], True),
], ids=["terminal", "terminal-color-no", "pipe", "pipe-color-yes"])
def test_a_plain_list_is_coloured_only_on_a_terminal(
        tmp_path, printed, monkeypatch, terminal, color, coloured):
    conf = _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)

    assert _run_cli(["list", *color]) == 0

    out, _err = printed.readouterr()
    if coloured:
        assert out.splitlines()[1] == "\033[1mRegistered projects:\033[0m"
        assert "  \033[1;36mdemo\033[0m\n" in out
    else:
        assert out == _listing(conf)


@pytest.mark.parametrize("level", [[], ["-q"]], ids=["default", "quiet"])
def test_list_pretty_prints_as_it_did(tmp_path, printed, monkeypatch, level):
    """``--pretty`` prints, whatever the level; on a terminal, in colour
    unless told not to."""
    conf = _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    assert _run_cli(["list", "--pretty", "--color", "no", *level]) == 0
    assert printed.readouterr().out == _listing(conf)

    assert _run_cli(["list", "--pretty", *level]) == 0
    out = printed.readouterr().out
    assert "\033[1mRegistered projects:\033[0m\n" in out
    assert "    \033[2mconfig:\033[0m  " + conf + "\n" in out


@LEVELS
def test_list_json_prints_the_document_alone(tmp_path, printed, level):
    conf = _register(tmp_path)

    assert _run_cli(["list", "--json", *level]) == 0

    out, err = printed.readouterr()
    assert json.loads(out) == json.loads(
        json.dumps(PROJECTS).replace("{conf}", conf))
    # what -vv logs goes to stderr
    assert all(line.startswith("[") for line in err.splitlines()), err


def test_list_pretty_table_heads_its_columns(tmp_path, printed):
    """The header row is the column names, in bold in colour; it began with
    ``True``, the flag that asked for bold."""
    conf = _register(tmp_path)
    widths = (7, len(conf), 7, len("bprj__demo__bprj_c1_net1 (ip=192.168.50.1, br=virbr50)"))
    header = "  ".join(name.ljust(width) for name, width in zip(
        ("PROJECT", "CONFIG", "RUNTIME", "NETWORKS"), widths, strict=True))

    assert _run_cli(["list", "--pretty", "table", "--color", "no"]) == 0
    assert printed.readouterr().out.splitlines()[1] == header

    assert _run_cli(["list", "--pretty", "table", "--color", "yes"]) == 0
    assert printed.readouterr().out.splitlines()[1] == f"\033[1m{header}\033[0m"


@pytest.mark.parametrize("color", [[], ["--color", "auto"], ["--color", "yes"],
                                   ["--color", "no"]],
                         ids=["default", "auto", "yes", "no"])
@pytest.mark.parametrize("terminal", [True, False], ids=["terminal", "pipe"])
@pytest.mark.parametrize("layout", [[], ["--pretty"], ["--pretty", "table"]],
                         ids=["plain", "pretty", "table"])
def test_list_is_coloured_on_a_terminal_unless_told(
        tmp_path, printed, monkeypatch, layout, terminal, color):
    """``auto``, the default, colours a terminal and not a pipe; ``yes``
    colours both, and ``no`` neither, whatever the layout."""
    _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)

    assert _run_cli(["list", *layout, *color]) == 0

    out = printed.readouterr().out
    coloured = color[1:] == ["yes"] or (terminal and color[1:] in ([], ["auto"]))
    assert ("\033[1m" in out) is coloured, out
    assert ("\033[" in out) is coloured, out


@pytest.mark.parametrize("color", [[], ["--color", "yes"]], ids=["default", "yes"])
@pytest.mark.parametrize("terminal", [True, False], ids=["terminal", "pipe"])
def test_list_json_is_never_coloured(tmp_path, printed, monkeypatch, terminal, color):
    _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)

    assert _run_cli(["list", "--json", *color]) == 0

    assert "\033[" not in printed.readouterr().out


@pytest.mark.parametrize("color", [[], ["--color", "auto"]], ids=["default", "auto"])
@pytest.mark.parametrize("layout", [[], ["--pretty"], ["--pretty", "table"]],
                         ids=["plain", "pretty", "table"])
def test_no_color_keeps_the_list_plain_on_a_terminal(
        tmp_path, printed, monkeypatch, layout, color):
    """``NO_COLOR`` set to anything turns ``auto`` off (https://no-color.org);
    ``--color yes`` still colours."""
    conf = _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")

    assert _run_cli(["list", *layout, *color]) == 0
    out = printed.readouterr().out
    assert "\033[" not in out, out
    if layout != ["--pretty", "table"]:
        assert out == _listing(conf)

    assert _run_cli(["list", *layout, "--color", "yes"]) == 0
    assert "\033[1m" in printed.readouterr().out


# ---------------------------------------------------------------------------
# the logger's own level prefixes (WARNING:, ERROR:) are coloured only where
# it writes to a terminal
# ---------------------------------------------------------------------------

class _Terminal(_Stdout):
    """This test's stdout, as a terminal."""

    def isatty(self) -> bool:
        return True


def _console_on(monkeypatch, terminal: bool) -> None:
    """The logger's console handler writes to this test's stdout, as a
    terminal or as a pipe."""
    for handler in log.handlers:
        if type(handler) is logging.StreamHandler:
            monkeypatch.setattr(handler, "stream",
                                _Terminal() if terminal else _Stdout())


def _corrupt_cache() -> None:
    """A projects cache that does not parse: ``list`` warns that it moved
    it aside, and lists nothing."""
    cache = Path(config_cache.DEFAULT_CACHE_DIR).expanduser()
    cache.mkdir(parents=True)
    (cache / "projects.json").write_text("{not json")


def _warned(out: str, coloured: bool) -> None:
    """*out* holds the one warning about the cache, its ``WARNING`` in
    yellow or plain."""
    warning = [line for line in out.splitlines() if "projects cache at" in line]
    assert len(warning) == 1, out
    prefix = "\033[33m\033[1mWARNING\033[0m: " if coloured else "WARNING: "
    assert warning[0].startswith(prefix + "projects cache at "), warning
    assert ("\033[" in warning[0]) is coloured, warning


@pytest.mark.parametrize("terminal,no_color,coloured", [
    (True, None, True),
    (False, None, False),
    (True, "1", False),
    (True, "", True),
], ids=["terminal", "pipe", "terminal-NO_COLOR", "terminal-NO_COLOR-empty"])
def test_the_log_is_coloured_only_on_a_terminal(
        printed, monkeypatch, terminal, no_color, coloured):
    """A pipe or a file gets ``WARNING: ``, not its escape codes, and so
    does a terminal while ``NO_COLOR`` is set to anything but nothing."""
    _console_on(monkeypatch, terminal)
    if no_color is not None:
        monkeypatch.setenv("NO_COLOR", no_color)
    _corrupt_cache()

    assert _run_cli(["list"]) == 0

    _warned(printed.readouterr().out, coloured)


@pytest.mark.parametrize("stdout_terminal", [True, False],
                         ids=["stdout-terminal", "stderr-terminal"])
def test_under_json_the_log_is_coloured_by_stderr(
        printed, monkeypatch, stdout_terminal):
    """``--json`` moves the log to stderr: whether its lines are coloured
    is stderr's to say, not stdout's."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout_terminal)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: not stdout_terminal)
    _corrupt_cache()

    assert _run_cli(["list", "--json"]) == 0

    out, err = printed.readouterr()
    assert json.loads(out) == {}
    _warned(err, coloured=not stdout_terminal)


@pytest.mark.parametrize("terminal,color,no_color,coloured", [
    (True, "no", None, False),
    (False, "yes", None, True),
    (False, "yes", "1", True),
    (True, "auto", None, True),
    (False, "auto", None, False),
], ids=["terminal-no", "pipe-yes", "pipe-yes-NO_COLOR", "terminal-auto",
        "pipe-auto"])
def test_list_color_says_it_for_the_log_too(
        printed, monkeypatch, terminal, color, no_color, coloured):
    """``--color`` is for the whole command: ``no`` never colours, ``yes``
    always, ``NO_COLOR`` or not. Once the command ends, the log is coloured
    by its stream again."""
    _console_on(monkeypatch, terminal)
    if no_color is not None:
        monkeypatch.setenv("NO_COLOR", no_color)
    _corrupt_cache()

    assert _run_cli(["list", "--color", color]) == 0
    _warned(printed.readouterr().out, coloured)

    log.warning("projects cache at the end")
    _warned(printed.readouterr().out, terminal and no_color is None)



def _lines(out: str, level: list[str], *lines: str) -> None:
    """Each of *lines* is a line of its own, as many times as it is given
    (once, unless it is given twice), at the default level, at ``-v`` and at
    ``-vv``; ``-q`` prints nothing."""
    if level == ["-q"]:
        assert out == ""
        return
    printed = out.splitlines()
    for line in lines:
        assert printed.count(line) == lines.count(line), (line, out)


# ---------------------------------------------------------------------------
# boxman update --dry-run
# ---------------------------------------------------------------------------

VM = "bprj__demo__bprj_c1_node01"
VM2 = "bprj__demo__bprj_c1_node02"

PROJECT = """\
project: demo
provider:
  libvirt:
    use_sudo: false
clusters:
  c1:
    workdir: {wd}
    base_image: tmpl
{networks}    vms: {vms}
"""
NET1 = """\
    networks:
      net1:
        mode: nat
        bridge:
          name: virbr50
        ip:
          address: 192.168.50.1
          netmask: 255.255.255.0
"""


def _conf(tmp_path: Path, networks: str = "", vms: str = "{node01: {}}") -> list[str]:
    """The project above, with *networks* and *vms*, and an app conf with
    the local runtime: the arguments that load them."""
    conf = tmp_path / "conf.yml"
    conf.write_text(PROJECT.format(wd=tmp_path / "c1", networks=networks, vms=vms))
    app_conf = tmp_path / "boxman.yml"
    app_conf.write_text("runtime: local\n")
    return ["--conf", str(conf), "--boxman-conf", str(app_conf)]


def _plan(action: str, **kw) -> dict:
    """A network's plan, as ``plan_network()`` returns it."""
    return {"action": action, "structural": [], "host_ops": [],
            "range_ops": [], "attached_vms": [], "actual": {},
            "inactive": False, **kw}


@pytest.fixture
def updating(tmp_path, monkeypatch, fake_shell):
    """``update --dry-run`` of a project whose cluster c1 holds node01;
    *existing* are the domains libvirt lists, and *diff* what the update of
    an existing VM finds, by VM name. With ``dry_run=False``, a real
    ``update``, which then gives each VM its key (not here)."""
    fake_shell.on(when=lambda call: True)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _inline)
    # the results of the inline workers, read back at once
    monkeypatch.setattr(vms_module, "Queue", queue.Queue)
    monkeypatch.setattr(BoxmanManager, "setup_ssh_access", lambda *a, **k: None)

    def run(*args, existing=(), diff=None, networks="", vms="{node01: {}}",
            verb=("update", "-y"), dry_run=True):
        fake_shell.on("virsh", "list", stdout="".join(f"{d}\n" for d in existing))

        def update_vm(self, vm_name, full_vm_name, vm_info, workdir, finish,
                      result_queue, **kwargs):
            details = (diff or {}).get(vm_name)
            result_queue.put((vm_name, {
                "status": (("dry_run" if dry_run else "updated") if details
                           else "no_change"),
                "details": details or ""}))

        monkeypatch.setattr(LibVirtSession, "update_vm", update_vm)
        return _run_cli([*_conf(tmp_path, networks, vms), *verb,
                         *(["--dry-run"] if dry_run else []), *args])

    return run


def _inline(self, tasks, **kwargs):
    """``_run_parallel``, the workers run in turn here: one that raises is a
    failure, named by its label."""
    results, failures = {}, {}
    for name, target, args in tasks:
        try:
            results[name] = target(*args)
        except Exception as exc:
            failures[name] = str(exc)
    return results, failures


@LEVELS
def test_update_dry_run_says_which_vms_it_would_add(printed, updating, level):
    assert updating(*level) == 0

    _lines(printed.readouterr().out, level,
           "VM(s) to add: node01",
           "[dry-run] would clone and configure new VMs")


@LEVELS
def test_update_dry_run_prints_what_it_would_change(printed, updating, level):
    assert updating(*level, existing=[VM], diff={"node01": "cpus: 1 -> 2"}) == 0

    _lines(printed.readouterr().out, level,
           "VM(s) to update: node01",
           "--- dry-run summary ---",
           "  node01: cpus: 1 -> 2")


@LEVELS
def test_update_dry_run_says_what_stays_and_what_goes(printed, updating, level):
    assert updating(*level, existing=[VM, VM2]) == 0

    _lines(printed.readouterr().out, level,
           "VM(s) to update: node01",
           "VM(s) to remove: node02",
           "no changes: node01",
           "[dry-run] would destroy the following VMs:",
           f"  {VM2}")


@LEVELS
def test_update_dry_run_of_a_project_with_no_vm_says_so(printed, updating, level):
    assert updating(*level, vms="{}") == 0

    _lines(printed.readouterr().out, level, "no VMs to add, update, or remove")


@pytest.mark.parametrize("plan,args,lines", [
    (_plan("create"), [], ["network c1/net1: not defined yet"]),
    (_plan("live", inactive=True, host_ops=[
        ("add-last", {"mac": "52:54:00:aa:bb:01", "ip": "192.168.50.10",
                      "name": "node01"})]), [],
     ["network c1/net1: add reservation 52:54:00:aa:bb:01 -> 192.168.50.10 (node01)",
      "[dry-run] network c1/net1: is defined but not running, would start it"]),
    (_plan("recreate", structural=["forward mode: nat -> route"],
           attached_vms=[VM]), ["--recreate-networks"],
     ["network c1/net1: forward mode: nat -> route (needs recreate)",
      f"[dry-run] would recreate network c1/net1 and reconnect: {VM}"]),
], ids=["create", "start-and-reserve", "recreate"])
@LEVELS
def test_update_dry_run_prints_its_network_plan(
        printed, updating, monkeypatch, level, plan, args, lines):
    monkeypatch.setattr(LibVirtSession, "plan_network", lambda *a, **k: plan)

    assert updating(*args, *level, networks=NET1) == 0

    _lines(printed.readouterr().out, level, *lines)



# ---------------------------------------------------------------------------
# the install-only media a dry run would eject
# ---------------------------------------------------------------------------

ISO = "/isos/installer.iso"
INSTALLING = (f"{{node01: {{boot_order: [cdrom, hd], "
              f"cdroms: [{{source: {ISO}, install_only: true}}]}}}}")


def _media(held: bool):
    from boxman.providers.libvirt.install_media import InstallMediaOutcome
    drives = [("sda", ISO)] if held else []
    return InstallMediaOutcome(held=drives, would_eject=drives)


@pytest.mark.parametrize("held,line", [
    (True, f"[dry-run] vm c1/node01: would eject its install-only media sda "
           f"({ISO}), now that its install is declared done"),
    (False, "vm c1/node01: no install-only medium is left in its drives; "
            "nothing to eject"),
], ids=["held", "nothing-left"])
@LEVELS
def test_finish_install_dry_run_says_what_it_would_eject(
        printed, updating, monkeypatch, level, held, line):
    monkeypatch.setattr(LibVirtSession, "eject_install_media",
                        lambda *a, **k: _media(held))

    assert updating(*level, vms=INSTALLING,
                    verb=("control", "finish-install")) == 0

    _lines(printed.readouterr().out, level, line)


@LEVELS
def test_update_dry_run_says_what_it_would_eject(
        printed, updating, monkeypatch, level):
    monkeypatch.setattr(LibVirtSession, "eject_install_media",
                        lambda *a, **k: _media(True))

    assert updating(*level, existing=[VM], vms=INSTALLING) == 0

    _lines(printed.readouterr().out, level,
           f"[dry-run] vm c1/node01: would eject its install-only media sda "
           f"({ISO}), now that its install is done")


# ---------------------------------------------------------------------------
# what a command did: the one line saying so is printed by default; the
# steps before it and the detail after it are printed from -v
# ---------------------------------------------------------------------------

def _outcome(out: str, level: list[str], *lines: str) -> None:
    """*lines* are all a plain run prints; ``-v`` and ``-vv`` print each of
    them once, among the rest; ``-q`` prints nothing."""
    if level == []:
        assert out.splitlines() == list(lines), out
    else:
        _lines(out, level, *lines)


def _in_turn(*answers: str):
    """A command that prints *answers* in turn, and the last one from then
    on."""
    left = list(answers)
    return lambda call: (left.pop(0) if len(left) > 1 else left[0]) + "\n"


AGENT_CONNECTED = (
    "<domain><devices><channel type='unix'><source mode='bind'/>"
    "<target type='virtio' name='org.qemu.guest_agent.0' state='connected'/>"
    "</channel></devices></domain>")


@pytest.mark.parametrize("verb,states,line", [
    ("suspend", ("running", "paused"), f"vm {VM} suspended"),
    ("resume", ("paused", "running"), f"vm {VM} resumed"),
    ("save", ("running", "shut off"), f"vm {VM} saved"),
], ids=["suspend", "resume", "save"])
@LEVELS
def test_control_says_what_it_did_to_each_vm(
        tmp_path, printed, fake_shell, level, verb, states, line):
    """``virsh domstate`` reads the state before and after; a resumed
    guest's clock already reads the host's."""
    fake_shell.on("virsh", "domstate", does=_in_turn(*states))
    fake_shell.on("virsh", "managedsave" if verb == "save" else verb)
    fake_shell.on("virsh", "list", stdout=f"{VM}\n")
    fake_shell.on("virsh", "dumpxml", stdout=AGENT_CONNECTED)
    fake_shell.on("virsh", "domtime", does=lambda call: f"Time: {int(time.time())}\n")

    assert _run_cli([*_conf(tmp_path), "control", verb, *level]) == 0

    _outcome(printed.readouterr().out, level, line)


@LEVELS
def test_control_start_says_a_vm_is_already_running(
        tmp_path, printed, fake_shell, level):
    fake_shell.on("virsh", "domstate", stdout="running\n")

    assert _run_cli([*_conf(tmp_path), "control", "start", *level]) == 0

    _outcome(printed.readouterr().out, level, f"vm {VM} is already running")


@pytest.mark.parametrize("verb", [["control", "start", "--restore"], ["up"]],
                         ids=" ".join)
@LEVELS
def test_a_vm_brought_back_from_its_saved_state_is_said_to_be(
        tmp_path, printed, fake_shell, monkeypatch, level, verb):
    """Its session starts it, and ``virsh domstate`` says it runs. What
    ``up`` prints after it is not this test's."""
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _inline)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    states = iter(["managedsave"])
    monkeypatch.setattr(BoxmanManager, "_get_vm_states",
                        lambda self: {VM: next(states, "running")})
    fake_shell.on(when=lambda call: True)
    fake_shell.on("virsh", "list", "--with-managed-save", stdout=f"{VM}\n")
    fake_shell.on("virsh", "domstate", stdout="running\n")
    # its clock already reads the host's
    fake_shell.on("virsh", "dumpxml", stdout=AGENT_CONNECTED)
    fake_shell.on("virsh", "domtime", does=lambda call: f"Time: {int(time.time())}\n")

    assert _run_cli([*_conf(tmp_path), *verb, *level]) == 0

    printed_lines = printed.readouterr().out.splitlines()
    assert printed_lines.count(f"vm {VM} is running") == (level != ["-q"])
    assert fake_shell.ran("virsh", "start")


COMPOSE = """\
version: '2.0'
project: demo
clusters:
  web:
    provider: docker-compose
    workdir: {wd}
    boxes:
      app:
        image: debian:12
"""


def _compose_conf(tmp_path: Path) -> list[str]:
    """A project of one docker-compose cluster, web, and an app conf with
    the local runtime: the arguments that load them."""
    conf = tmp_path / "conf.yml"
    conf.write_text(COMPOSE.format(wd=tmp_path / "web"))
    app_conf = tmp_path / "boxman.yml"
    app_conf.write_text("runtime: local\n")
    return ["--conf", str(conf), "--boxman-conf", str(app_conf)]


@pytest.mark.parametrize("verb,compose,line", [
    ("suspend", "pause", "cluster web suspended"),
    ("resume", "unpause", "cluster web resumed"),
], ids=["suspend", "resume"])
@LEVELS
def test_control_says_what_it_did_to_each_compose_cluster(
        tmp_path, printed, fake_shell, level, verb, compose, line):
    """One ``docker compose pause`` for the whole cluster, so one line, as
    for a VM. The compose command is a step, printed from ``-v``."""
    fake_shell.on("env", "docker", "compose", compose)

    assert _run_cli([*_compose_conf(tmp_path), "control", verb, *level]) == 0

    _outcome(printed.readouterr().out, level, line)
    assert fake_shell.ran("env", "docker", "compose", compose).argv[-1] == compose


@pytest.mark.parametrize("verb,compose", [
    ("suspend", "pause"), ("resume", "unpause")], ids=["suspend", "resume"])
def test_a_compose_cluster_not_paused_is_not_said_to_be(
        tmp_path, printed, fake_shell, verb, compose):
    fake_shell.on("env", "docker", "compose", compose, stderr="no such project",
                  code=1)

    assert _run_cli([*_compose_conf(tmp_path), "control", verb]) == 2

    out = printed.readouterr().out
    assert f"[web] {compose} failed" in out, out
    assert "cluster web" not in out, out


class _Libvirt(_RevertingLibvirt):
    """The libvirt double that takes, reverts to and deletes the snapshots
    of one VM, node01."""
    VM = VM


@pytest.fixture
def snapshots(tmp_path, monkeypatch) -> Iterator[_Libvirt]:
    """node01, shut off, on a libvirt that does what is asked of its
    snapshots; the workers run in turn here."""
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _inline)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    (tmp_path / "c1").mkdir()
    libvirt = _Libvirt(tmp_path / "c1", state="shut off")
    execute, shell = _restoring(None, libvirt)
    with execute, shell:
        yield libvirt


@LEVELS
def test_snapshot_take_says_which_vm_it_took_it_of(
        tmp_path, printed, snapshots, level):
    """The one line naming the VM and the snapshot; that all of them were
    verified, after it, is printed from ``-v``."""
    assert _run_cli([*_conf(tmp_path), "snapshot", "take", "--name", "s1",
                     *level]) == 0

    _outcome(printed.readouterr().out, level, f"snapshot ok: {VM} / 's1'")
    assert list(snapshots.snapshots) == ["s1"]


@pytest.mark.parametrize("verb,name", [
    (["snapshot", "restore", "--name", "s1"], "s1"),
    (["snapshot", "restore"], "s2"),
    (["restore"], "s2"),
], ids=["named", "latest", "restore"])
@LEVELS
def test_a_restore_says_which_snapshot_each_vm_is_on(
        tmp_path, printed, snapshots, level, verb, name):
    """With no ``--name`` it is the latest one, which only this line
    names. What the revert warns of, at every level, is not this test's."""
    snapshots.take("s1")
    snapshots.take("s2")

    assert _run_cli([*_conf(tmp_path), *verb, *level]) == 0

    out = "".join(line for line in printed.readouterr().out.splitlines(True)
                  if not line.startswith("WARNING: "))
    _outcome(out, level, f"restored: {VM} to '{name}'")


@LEVELS
def test_snapshot_delete_says_which_vm_it_deleted_it_of(
        tmp_path, printed, snapshots, level):
    snapshots.take("s1")

    assert _run_cli([*_conf(tmp_path), "snapshot", "delete", "--name", "s1",
                     *level]) == 0

    _outcome(printed.readouterr().out, level, f"Snapshot s1 deleted for VM {VM}")
    assert snapshots.snapshots == {}


@pytest.fixture
def two_vms(tmp_path, monkeypatch, fake_shell) -> list[str]:
    """node01 and node02, neither holding saved state, each with a snapshot
    s1 that is valid; the workers run in turn here. The arguments that load
    them."""
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _inline)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    fake_shell.on("virsh", "list")
    monkeypatch.setattr(LibVirtSession, "validate_snapshot",
                        lambda *a: (True, []))
    return _conf(tmp_path, vms="{node01: {}, node02: {}}")


@pytest.mark.parametrize("level", [[], ["-v"]], ids=["default", "verbose"])
def test_a_vm_whose_take_failed_is_not_said_to_have_it(
        printed, two_vms, monkeypatch, level):
    """The snapshot that is valid on node02 is an older one of the name."""
    monkeypatch.setattr(LibVirtSession, "snapshot_take",
                        lambda self, vm_name, **kw: vm_name == VM)

    assert _run_cli([*two_vms, "snapshot", "take", "--name", "s1", *level]) == 2

    out = printed.readouterr().out
    assert out.count(f"snapshot ok: {VM} / 's1'\n") == 1, out
    assert f"snapshot ok: {VM2}" not in out, out
    assert f"take failed for {VM2}" in out, out


def test_a_vm_restored_in_a_later_round_is_said_so_once(
        printed, two_vms, monkeypatch):
    rounds = []

    def restore(self, vm_name, snapshot_name):
        rounds.append(vm_name)
        return vm_name == VM or rounds.count(VM2) == 2

    monkeypatch.setattr(LibVirtSession, "snapshot_restore", restore)

    assert _run_cli([*two_vms, "snapshot", "restore", "--name", "s1"]) == 0

    assert rounds == [VM, VM2, VM2]
    assert printed.readouterr().out.splitlines() == [
        f"restored: {VM} to 's1'",
        f"WARNING: failed: {VM2} to 's1', will retry",
        f"restored: {VM2} to 's1'"]


def test_a_snapshot_not_deleted_is_not_said_to_be(printed, two_vms, monkeypatch):
    monkeypatch.setattr(LibVirtSession, "snapshot_delete",
                        lambda self, vm_name, snapshot_name: vm_name == VM)

    assert _run_cli([*two_vms, "snapshot", "delete", "--name", "s1"]) == 2

    out = printed.readouterr().out
    assert out.count(f"Snapshot s1 deleted for VM {VM}\n") == 1, out
    assert f"deleted for VM {VM2}" not in out, out


@pytest.mark.parametrize("args,done", [
    ([], "compressed"), (["--decompress"], "decompressed")],
    ids=["compress", "decompress"])
@LEVELS
def test_compress_snapshots_says_how_many_it_did(
        tmp_path, printed, fake_shell, level, args, done):
    """Of node01's two snapshots, one saved its memory."""
    image = tmp_path / "s1.raw"
    (tmp_path / ("s1.raw.zst" if args else "s1.raw")).write_bytes(b"memory")
    fake_shell.on("virsh", "snapshot-list", stdout="s1\ns2\n")
    for name, memory in (
            ("s1", f"<memory snapshot='external' file='{image}'/>"), ("s2", "")):
        fake_shell.on(
            "virsh", "snapshot-dumpxml", name,
            stdout=f"<domainsnapshot><name>{name}</name>{memory}</domainsnapshot>")
    fake_shell.on("command", "-v", "zstd")
    fake_shell.on("zstd")

    assert _run_cli([*_conf(tmp_path), "storage", "compress-snapshots", *args,
                     *level]) == 0

    _outcome(printed.readouterr().out, level,
             f"{done} 1/1 snapshot memory file(s) for {VM}")
    assert len(fake_shell.runs("zstd", "-q")) == 1


def _memory_of(fake_shell, tmp_path: Path, **snapshots: list[str]) -> None:
    """The snapshots of node01 and node02 (``node01=["s1", ...]``), each with
    its memory image on disk, ``<node>-<snapshot>.raw``; zstd is there."""
    fake_shell.on("command", "-v", "zstd")
    fake_shell.on("zstd")
    for node, names in snapshots.items():
        vm = f"bprj__demo__bprj_c1_{node}"
        fake_shell.on("virsh", "snapshot-list", vm, stdout="\n".join(names) + "\n")
        for name in names:
            image = tmp_path / f"{node}-{name}.raw"
            image.write_bytes(b"memory")
            fake_shell.on(
                "virsh", "snapshot-dumpxml", vm, name,
                stdout=f"<domainsnapshot><name>{name}</name><memory "
                       f"snapshot='external' file='{image}'/></domainsnapshot>")


def _zstd_refuses(fake_shell, tmp_path):
    image = tmp_path / "node01-s1.raw"
    fake_shell.on("zstd", when=lambda call: str(image) in call.argv, code=1,
                  stderr="zstd: error 70 : Write error :\nNo space left on device\n")
    return f"zstd compress failed for {image}: zstd: error 70 : Write error : " \
           f"No space left on device"


def _zstd_is_missing(fake_shell, tmp_path):
    fake_shell.on("command", "-v", "zstd", code=1)
    return "zstd not found in runtime — install zstd in the docker image / " \
           "host to compress memory files"


def _list_is_refused(fake_shell, tmp_path):
    fake_shell.on("virsh", "snapshot-list", VM, code=1,
                  stderr=f"error: failed to get domain '{VM}'\n\n")
    return f"could not list the snapshots of vm {VM}: error: failed to get " \
           f"domain '{VM}'"


def _list_does_not_run(fake_shell, tmp_path):
    fake_shell.on("virsh", "snapshot-list", VM, raises=OSError("virsh: not found"))
    return f"could not list the snapshots of vm {VM}: virsh: not found"


def _snapshot_is_refused(fake_shell, tmp_path):
    fake_shell.on("virsh", "snapshot-dumpxml", VM, "s1", code=1,
                  stderr="error: denied\n")
    return f"could not read snapshot s1 of vm {VM}: error: denied"


def _snapshot_does_not_parse(fake_shell, tmp_path):
    fake_shell.on("virsh", "snapshot-dumpxml", VM, "s1", stdout="<domainsnapshot>")
    return f"could not read snapshot s1 of vm {VM}: its XML does not parse: " \
           f"no element found: line 1, column 16"


def _image_cannot_be_looked_up(fake_shell, tmp_path):
    """A link to itself: there, and no path through it can be followed."""
    image = tmp_path / "node01-s1.raw"
    image.unlink()
    image.symlink_to(image)
    return f"could not look up {image}: Too many levels of symbolic links"


@pytest.mark.parametrize("level", [[], ["-q"]], ids=["default", "quiet"])
@pytest.mark.parametrize("refusal,node01,node02", [
    (_zstd_refuses, "1/2", "1/1"),
    (_zstd_is_missing, "0/2", "0/1"),
    (_list_is_refused, None, "1/1"),
    (_list_does_not_run, None, "1/1"),
    (_snapshot_is_refused, "1/1", "1/1"),
    (_snapshot_does_not_parse, "1/1", "1/1"),
    (_image_cannot_be_looked_up, "1/1", "1/1"),
], ids=lambda value: getattr(value, "__name__", None))
def test_a_compress_that_failed_in_part_ends_by_naming_what_did(
        tmp_path, printed, fake_shell, level, refusal, node01, node02):
    """node01's s1, or its list; the rest is compressed first. One error
    line, exit 2, and no 0/0 for a VM whose images are not known."""
    _memory_of(fake_shell, tmp_path, node01=["s1", "s2"], node02=["s1"])
    error = refusal(fake_shell, tmp_path)

    assert _run_cli([*_conf(tmp_path, vms="{node01: {}, node02: {}}"),
                     "storage", "compress-snapshots", *level]) == 2

    done = [f"compressed {count} snapshot memory file(s) for {vm}"
            for vm, count in ((VM, node01), (VM2, node02)) if count]
    assert printed.readouterr().out.splitlines() == [
        *(done if not level else []), f"ERROR: {error}"]


def test_a_decompress_that_failed_names_the_file(tmp_path, printed, fake_shell):
    _memory_of(fake_shell, tmp_path, node01=["s1", "s2"])
    for name in ("s1", "s2"):
        (tmp_path / f"node01-{name}.raw").rename(tmp_path / f"node01-{name}.raw.zst")
    image = tmp_path / "node01-s2.raw.zst"
    fake_shell.on("zstd", when=lambda call: str(image) in call.argv, code=1)

    assert _run_cli([*_conf(tmp_path), "storage", "compress-snapshots",
                     "--decompress"]) == 2

    assert printed.readouterr().out.splitlines() == [
        f"decompressed 1/2 snapshot memory file(s) for {VM}",
        f"ERROR: zstd decompress failed for {image}: zstd did not say why"]


def _ends(out: str, level: list[str], line: str) -> None:
    """*line* is the last one printed, and is printed once; ``-q`` does not
    print it. What a command prints before it, a prompt's plan or the
    connection information, is not looked at."""
    if level == ["-q"]:
        assert line not in out, out
    else:
        assert out.splitlines()[-1] == line, out
        assert out.splitlines().count(line) == 1, out


@pytest.fixture
def bringing_up(tmp_path, monkeypatch, fake_shell):
    """``up`` of node01, in the state it is given; every command boxman
    runs works, its session brings the VM up, and no guest has an
    address."""
    fake_shell.on(when=lambda call: True)
    for verb in ("start_vm", "resume_vm", "restore_vm"):
        monkeypatch.setattr(LibVirtSession, verb, lambda *a, **k: True)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _inline)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    def run(state: str | None, *args) -> int:
        # running, once up has read the state it finds
        states = _in_turn(state or "", "running")
        monkeypatch.setattr(
            BoxmanManager, "_get_vm_states",
            lambda self: {VM: states(None).strip()} if state else {})
        return _run_cli([*_conf(tmp_path), "up", *args])

    return run


@pytest.mark.parametrize("state", ["running", "shut off", "paused", "managedsave"])
@LEVELS
def test_up_ends_by_saying_the_infrastructure_is_up(
        printed, bringing_up, level, state):
    """A VM started, resumed, restored, or already running."""
    assert bringing_up(state, *level) == 0

    _ends(printed.readouterr().out, level, "infrastructure is up")


@pytest.mark.parametrize("found,args", [
    ([], []), ([VM], ["--force"])], ids=["no-vm", "one-of-two"])
@LEVELS
def test_an_up_that_provisions_ends_by_saying_so_too(
        tmp_path, printed, monkeypatch, level, found, args):
    """No VM is there, or not every one and it is told to start over:
    ``up`` provisions, which raises if it could not. The line is ``up``'s,
    not ``provision``'s, and there is one."""
    provisioned = []
    monkeypatch.setattr(BoxmanManager, "_provision",
                        lambda self, cli_args: provisioned.append(True))
    monkeypatch.setattr(BoxmanManager, "_get_vm_states",
                        lambda self: dict.fromkeys(found, "running"))

    assert _run_cli([*_conf(tmp_path, vms="{node01: {}, node02: {}}"), "up",
                     *args, *level]) == 0

    out = printed.readouterr().out
    _ends(out, level, "infrastructure is up")
    assert "provision complete" not in out, out
    assert provisioned == [True]


@pytest.mark.parametrize("state", ["running", "shut off"])
def test_an_up_that_failed_does_not_say_so(
        printed, bringing_up, monkeypatch, state):
    """The VM is up; the ssh config, written last, could not be."""
    monkeypatch.setattr(BoxmanManager, "_rewrite_ssh_config",
                        lambda self: ["the ssh config could not be written"])

    assert bringing_up(state, "-v") == 2

    out = printed.readouterr().out
    assert "the ssh config could not be written" in out, out
    assert "infrastructure is up" not in out, out


APP_UP = json.dumps({"Service": "app", "Name": "demo_web-app-1",
                     "State": "running"}) + "\n"


@LEVELS
def test_up_of_containers_alone_says_so(tmp_path, printed, fake_shell, level):
    """A first ``up`` provisions; the second finds the project there and
    brings the cluster up again, of which a plain run said nothing."""
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("env", "docker", "compose", "ps", stdout=APP_UP)
    args = [*_compose_conf(tmp_path), "up", *level]

    assert _run_cli(args) == 0
    out = printed.readouterr().out
    _ends(out, level, "infrastructure is up")
    assert "provision complete" not in out, out

    assert _run_cli(args) == 0
    _outcome(printed.readouterr().out, level, "infrastructure is up")


def _app_once_up(fake_shell, state: str, **up) -> None:
    """Container app, which ``docker compose ps`` lists only once ``docker
    compose up`` (answered *up*) has made it, in *state*."""
    app = json.dumps({
        "Service": "app", "Name": "demo_web-app-1", "State": state,
        "Publishers": [{"PublishedPort": 8080, "TargetPort": 80}]}) + "\n"
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("env", "docker", "compose", "up", **up)
    fake_shell.on(
        "env", "docker", "compose", "ps",
        does=lambda call: app if fake_shell.runs(
            "env", "docker", "compose", "up") else "")


CONTAINERS = """\
=== vm connection information ===
cluster: web (docker-compose)
container: app  [{state}]
  published ports: 8080->80
  connect: boxman exec web.app

"""


@pytest.mark.parametrize("verb,line", [
    ("provision", "provision complete"), ("up", "infrastructure is up")],
    ids=["provision", "up"])
@LEVELS
def test_a_first_run_of_containers_alone_shows_them(
        tmp_path, printed, fake_shell, level, verb, line):
    """Under the header, which had nothing under it; as they are once they
    are up, not before."""
    _app_once_up(fake_shell, "running")

    assert _run_cli([*_compose_conf(tmp_path), verb, *level]) == 0

    out = printed.readouterr().out
    shown = CONTAINERS.format(state="running")
    if level == []:
        assert out == f"{shown}{line}\n"
    elif level == ["-q"]:
        assert out == ""
    else:
        for row in shown.splitlines()[:-1]:
            assert out.splitlines().count(row) == 1, out


def test_a_cluster_that_did_not_come_up_is_shown_before_the_error(
        tmp_path, printed, fake_shell):
    """And so is what else the project has, a VM's address say."""
    _app_once_up(fake_shell, "exited", stderr="unhealthy", code=1)

    assert _run_cli([*_compose_conf(tmp_path), "provision"]) == 2

    shown, _, error = printed.readouterr().out.rpartition("\n\n")
    assert CONTAINERS.format(state="exited") in f"{shown}\n\n"
    assert error.startswith("ERROR: ") and "web" in error, error


@LEVELS
def test_provision_ends_by_saying_it_is_complete(
        tmp_path, printed, fake_shell, level):
    """The project there already, ``--force`` takes it down first, which is
    said as its own step: it is gone whatever becomes of the new one."""
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("virsh", "list")
    args = [*_compose_conf(tmp_path), "provision", *level]

    assert _run_cli(args) == 0
    _ends(printed.readouterr().out, level, "provision complete")

    assert _run_cli([*args, "--force"]) == 0
    out = printed.readouterr().out
    _ends(out, level, "provision complete")
    assert out.splitlines().count("deprovision complete") == (level != ["-q"])


def test_a_provision_that_failed_does_not_say_so(tmp_path, printed, fake_shell):
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("env", "docker", "compose", "up", stderr="no such image", code=1)

    assert _run_cli([*_compose_conf(tmp_path), "provision", "-v"]) == 2

    out = printed.readouterr().out
    assert "compose up failed" in out, out
    assert "provision complete" not in out, out


@LEVELS
def test_deprovision_says_it_is_complete(tmp_path, printed, fake_shell, level):
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("virsh", "list")
    args = _compose_conf(tmp_path)
    assert _run_cli([*args, "up"]) == 0
    printed.readouterr()

    assert _run_cli([*args, "deprovision", *level]) == 0

    _outcome(printed.readouterr().out, level, "deprovision complete")
    assert fake_shell.ran("env", "docker", "compose", "down")


def test_a_deprovision_that_failed_does_not_say_so(tmp_path, printed, fake_shell):
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("virsh", "list")
    args = _compose_conf(tmp_path)
    assert _run_cli([*args, "up"]) == 0
    fake_shell.on("env", "docker", "compose", "down", stderr="busy", code=1)

    assert _run_cli([*args, "deprovision", "-v"]) == 2

    out = printed.readouterr().out
    assert "deprovision did not complete" in out, out
    assert "deprovision complete" not in out, out


@LEVELS
def test_destroy_ends_by_saying_it_is_complete(
        tmp_path, printed, fake_shell, level):
    """After the plan, which is printed at every level; a second one has
    nothing left to destroy, and says so."""
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("virsh", "list")
    args = _compose_conf(tmp_path)
    assert _run_cli([*args, "up"]) == 0
    printed.readouterr()

    assert _run_cli([*args, "destroy", "-y", *level]) == 0
    out = printed.readouterr().out
    _ends(out, level, "destroy complete")
    # one of its steps, which the line above covers
    assert "deprovision complete" not in out, out

    assert _run_cli([*args, "destroy", "-y", *level]) == 0
    _outcome(printed.readouterr().out, level,
             "nothing to do — project 'demo' is not registered, no workspace "
             "dir, no runtime state on disk")


def test_a_destroy_that_failed_does_not_say_so(tmp_path, printed, fake_shell):
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("docker", "compose")
    fake_shell.on("virsh", "list")
    args = _compose_conf(tmp_path)
    assert _run_cli([*args, "up"]) == 0
    fake_shell.on("env", "docker", "compose", "down", stderr="busy", code=1)

    assert _run_cli([*args, "destroy", "-y", "-v"]) == 2

    out = printed.readouterr().out
    assert "destroy did not complete" in out, out
    assert "destroy complete" not in out, out


def _docker_conf(tmp_path: Path, fake_shell, runtime_config: str = "") -> list[str]:
    """node01's project under the docker runtime, in whose container the
    CLI makes its workdir: the arguments that load it."""
    fake_shell.on("mkdir")
    args = _conf(tmp_path)
    (tmp_path / "boxman.yml").write_text(f"runtime: docker\n{runtime_config}")
    return args


@LEVELS
def test_destroy_runtime_says_when_there_is_nothing_to_do(
        tmp_path, printed, fake_shell, monkeypatch, level):
    """A plan with no action in it, which ``plan_destroy_runtime()`` does
    not make today."""
    monkeypatch.setattr(DockerComposeRuntime, "plan_destroy_runtime",
                        lambda self: {"actions": []})

    assert _run_cli([*_docker_conf(tmp_path, fake_shell), "destroy-runtime", "-y",
                     *level]) == 0

    _outcome(printed.readouterr().out, level, "nothing to do")


@LEVELS
def test_destroy_runtime_ends_by_saying_it_is_complete(
        tmp_path, printed, fake_shell, level):
    """After the plan, which is printed at every level."""
    fake_shell.on("docker")

    assert _run_cli([*_docker_conf(tmp_path, fake_shell), "destroy-runtime", "-y",
                     *level]) == 0

    _ends(printed.readouterr().out, level, "destroy-runtime complete")
    assert fake_shell.ran("docker", "compose", "down")
    assert not (tmp_path / ".boxman").exists()


@pytest.mark.parametrize("code,runtime_config,said", [
    (2, "", "docker compose down --volumes --remove-orphans failed"),
    (0, "runtime_config:\n  compose_file: /nowhere/docker-compose.yml\n",
     "no compose file found — nothing to tear down"),
], ids=["failed", "no-compose-file"])
def test_a_runtime_not_torn_down_is_not_said_to_be(
        tmp_path, printed, fake_shell, code, runtime_config, said):
    fake_shell.on("docker")
    fake_shell.on("docker", "compose", "down", stderr="busy", code=1)

    assert _run_cli([*_docker_conf(tmp_path, fake_shell, runtime_config),
                     "destroy-runtime", "-y", "-v"]) == code

    out = printed.readouterr().out
    assert said in out, out
    assert "destroy-runtime complete" not in out, out


SNAPSHOTS = {"s1": {"created": "2026-12-25T10:00:00+00:00", "description": "",
                    "boxes": {"app": "boxman/demo_web_app:s1"}}}


def _snapshots_of_web(tmp_path: Path) -> Path:
    """The record of cluster web's snapshots, holding s1."""
    record = tmp_path / "web" / "snapshots.json"
    record.parent.mkdir()
    record.write_text(json.dumps(SNAPSHOTS))
    return record


@LEVELS
def test_control_start_says_which_compose_cluster_it_started(
        tmp_path, printed, fake_shell, level):
    fake_shell.on("env", "docker", "compose", "start")

    assert _run_cli([*_compose_conf(tmp_path), "control", "start", *level]) == 0

    _outcome(printed.readouterr().out, level, "cluster web started")


@LEVELS
def test_snapshot_take_says_which_compose_cluster_it_took_it_of(
        tmp_path, printed, fake_shell, level):
    """One line for the cluster, after the warning, at every level, that
    its volumes are not in it."""
    fake_shell.on("env", "docker", "compose", "ps", stdout=APP_UP)
    fake_shell.on("docker", "commit")

    assert _run_cli([*_compose_conf(tmp_path), "snapshot", "take",
                     "--name", "s1", *level]) == 0

    out = "".join(line for line in printed.readouterr().out.splitlines(True)
                  if not line.startswith("WARNING: "))
    _outcome(out, level, "snapshot ok: cluster web / 's1'")
    assert list(json.loads((tmp_path / "web/snapshots.json").read_text())) == ["s1"]


@pytest.mark.parametrize("name", [["--name", "s1"], []], ids=["named", "latest"])
@LEVELS
def test_a_restore_says_which_snapshot_each_compose_cluster_is_on(
        tmp_path, printed, fake_shell, level, name):
    _snapshots_of_web(tmp_path)
    fake_shell.on("docker")
    fake_shell.on("env", "docker", "compose")

    assert _run_cli([*_compose_conf(tmp_path), "snapshot", "restore", *name,
                     *level]) == 0

    _outcome(printed.readouterr().out, level, "restored: cluster web to 's1'")
    assert fake_shell.ran("env", "docker", "compose", "up", "--force-recreate")


@LEVELS
def test_snapshot_delete_says_which_compose_cluster_it_deleted_it_of(
        tmp_path, printed, fake_shell, level):
    record = _snapshots_of_web(tmp_path)
    fake_shell.on("docker", "image", "rm")

    assert _run_cli([*_compose_conf(tmp_path), "snapshot", "delete",
                     "--name", "s1", *level]) == 0

    _outcome(printed.readouterr().out, level, "Snapshot s1 deleted for cluster web")
    assert json.loads(record.read_text()) == {}


@pytest.mark.parametrize("args,refused,line", [
    (["control", "start"], ["env", "docker", "compose", "start"],
     "cluster web started"),
    (["snapshot", "take", "--name", "s2"], ["docker", "commit"],
     "snapshot ok: cluster"),
    (["snapshot", "restore", "--name", "s1"], ["env", "docker", "compose", "up"],
     "restored:"),
    (["snapshot", "delete", "--name", "s1"], ["docker", "image", "rm"],
     "deleted for"),
], ids=["start", "take", "restore", "delete"])
def test_what_docker_refused_is_not_said_to_be_done(
        tmp_path, printed, fake_shell, args, refused, line):
    _snapshots_of_web(tmp_path)
    fake_shell.on("docker")
    fake_shell.on("env", "docker", "compose")
    fake_shell.on("env", "docker", "compose", "ps", stdout=APP_UP)
    fake_shell.on(*refused, stderr="refused", code=1)

    assert _run_cli([*_compose_conf(tmp_path), *args, "-v"]) == 2

    out = printed.readouterr().out
    assert "failed" in out and line not in out, out


def _drives(iso: str) -> str:
    """What ``virsh domblklist --details`` prints for node01, its CD-ROM
    drive holding *iso* (``-``: nothing)."""
    return (" Type   Device   Target   Source\n"
            "------------------------------------------------\n"
            " file   disk     vda      /c1/node01.qcow2\n"
            f" file   cdrom    sda      {iso}\n")


@pytest.mark.parametrize("held,line", [
    (True, f"vm c1/node01: ejected install-only medium {ISO} from sda: its "
           f"install is declared done"),
    (False, "vm c1/node01: no install-only medium is left in its drives; "
            "nothing to eject"),
], ids=["held", "nothing-left"])
@LEVELS
def test_finish_install_says_what_it_ejected(
        tmp_path, printed, fake_shell, level, held, line):
    """node01 is shut off: its medium leaves the persistent definition."""
    fake_shell.on("virsh", "domstate", stdout="shut off\n")
    fake_shell.on("virsh", "domblklist", stdout=_drives(ISO if held else "-"))
    fake_shell.on("virsh", "change-media")

    assert _run_cli([*_conf(tmp_path, vms=INSTALLING),
                     "control", "finish-install", *level]) == 0

    _outcome(printed.readouterr().out, level, line)
    ejects = fake_shell.runs("virsh", "change-media")
    assert [call.argv[-5:] for call in ejects] == (
        [[VM, "sda", "--eject", "--force", "--config"]] if held else [])


@LEVELS
def test_update_says_what_it_updated(printed, updating, level):
    """What it changed on the VM is the detail, from ``-v``."""
    assert updating(*level, existing=[VM], diff={"node01": "cpus: 1 -> 2"},
                    dry_run=False) == 0

    out = printed.readouterr().out
    _lines(out, level, "updated: node01")
    assert ("  node01: cpus: 1 -> 2" in out.splitlines()) is (level in (["-v"], ["-vv"]))
    assert ("VM(s) to update: node01" in out.splitlines()) is (level in (["-v"], ["-vv"]))


@LEVELS
def test_update_says_what_it_left_as_it_was(printed, updating, level):
    assert updating(*level, existing=[VM], dry_run=False) == 0

    _lines(printed.readouterr().out, level, "no changes: node01")


@LEVELS
def test_an_update_ejects_as_one_step_of_its_own(printed, updating, monkeypatch, level):
    """An ISO-boot VM whose install is done loses its install-only media on
    a real update: one step of the update, printed from ``-v``, unlike what
    ``control finish-install`` ejects."""
    from boxman.providers.libvirt.install_media import InstallMediaOutcome
    drives = [("sda", ISO)]
    monkeypatch.setattr(LibVirtSession, "eject_install_media", lambda *a, **k: (
        InstallMediaOutcome(held=drives, ejected=drives)))

    assert updating(*level, existing=[VM], vms=INSTALLING, dry_run=False) == 0

    out = printed.readouterr().out
    _lines(out, level, "no changes: node01")
    ejected = (f"vm c1/node01: ejected install-only medium {ISO} from sda: its "
               f"install is done")
    assert (ejected in out.splitlines()) is (level in (["-v"], ["-vv"])), out


VM3 = "bprj__demo__bprj_c1_node03"


@LEVELS
def test_update_says_which_vms_it_removed(printed, updating, monkeypatch, level):
    removed = []
    monkeypatch.setattr(BoxmanManager, "_destroy_removed_vm",
                        lambda self, name: removed.append(name))

    assert updating(*level, existing=[VM, VM2, VM3], dry_run=False) == 0

    assert sorted(removed) == [VM2, VM3]
    _lines(printed.readouterr().out, level, "removed 2 VM(s): node02, node03")


@pytest.mark.parametrize("level", [[], ["-q"]], ids=["default", "quiet"])
def test_update_does_not_count_a_vm_it_could_not_remove(
        printed, updating, monkeypatch, level):
    """node03's teardown fails: the run says which one went, and ends with
    the one that did not."""
    def destroy(self, name):
        if name == VM3:
            raise RuntimeError("its disk could not be removed")

    monkeypatch.setattr(BoxmanManager, "_destroy_removed_vm", destroy)

    assert updating(*level, existing=[VM, VM2, VM3], dry_run=False) == 2

    out = printed.readouterr().out
    lines = out.splitlines()
    assert ("removed 1 VM(s): node02" in lines) is (level == [])
    assert not any(line.startswith("removed 2 VM(s)") for line in lines), out
    assert (f"update finished with 1 failure(s): {VM3}: its disk could not be "
            f"removed") in out


NET = "bprj__demo__bprj__clstr__c1__clstr__net1"


@pytest.fixture
def network_session(monkeypatch):
    """libvirt does what a reconcile asks of it."""
    monkeypatch.setattr(LibVirtSession, "define_network", lambda *a, **k: True)
    monkeypatch.setattr(LibVirtSession, "apply_network_live_plan", lambda *a, **k: True)
    monkeypatch.setattr(LibVirtSession, "remove_network", lambda *a, **k: True)
    monkeypatch.setattr(LibVirtSession, "reattach_domain_network",
                        lambda *a, **k: "reattached")
    # a recreated network's guests are waited for
    monkeypatch.setattr(BoxmanManager, "wait_for_vm_ips", lambda *a, **k: True)


@pytest.mark.parametrize("plan,args,outcome", [
    (_plan("create"), [], "created"),
    (_plan("live", host_ops=[
        ("add-last", {"mac": "52:54:00:aa:bb:01", "ip": "192.168.50.10",
                      "name": "node01"})]), [], "updated"),
    (_plan("recreate", structural=["forward mode: nat -> route"],
           attached_vms=[VM]), ["--recreate-networks"], "recreated"),
], ids=["created", "updated", "recreated"])
@LEVELS
def test_update_says_what_it_did_to_each_network(
        printed, updating, network_session, monkeypatch, level, plan, args,
        outcome):
    """Its plan, before it, is printed from ``-v``."""
    monkeypatch.setattr(LibVirtSession, "plan_network", lambda *a, **k: plan)

    assert updating(*args, *level, existing=[VM], networks=NET1, dry_run=False) == 0

    out = printed.readouterr().out
    _lines(out, level, f"network {NET}: {outcome}", "no changes: node01")
    planned = [line for line in out.splitlines() if line.startswith("network c1/net1")]
    assert bool(planned) is (level in (["-v"], ["-vv"])), out


@pytest.mark.parametrize("level", [[], ["-v"]], ids=["default", "verbose"])
def test_a_network_update_left_alone_is_not_said_to_be_done(
        printed, updating, network_session, monkeypatch, level):
    """A recreate not allowed is warned about; the network's ``skipped`` is
    printed from ``-v``."""
    monkeypatch.setattr(LibVirtSession, "plan_network", lambda *a, **k: _plan(
        "recreate", structural=["forward mode: nat -> route"], attached_vms=[VM]))

    assert updating(*level, existing=[VM], networks=NET1, dry_run=False) == 0

    out = printed.readouterr().out
    assert "Re-run with --recreate-networks to apply them" in out
    assert (f"network {NET}: skipped" in out.splitlines()) is (level == ["-v"])


@LEVELS
def test_import_image_says_which_vm_it_imported(tmp_path, printed, fake_shell, level):
    """The disk it copied and the connection it defined it on are the
    detail, from ``-v``."""
    manifest = _build_package(tmp_path / "pkg")
    dst = tmp_path / "dst"
    fake_shell.on("virsh", "list", "--all", "--name", stdout="other-vm\n")
    fake_shell.on("rsync", does=lambda call: shutil.copyfile(call.argv[3], call.argv[4]))
    fake_shell.on("sha256sum", does=lambda call: f"dead  {call.argv[1]}\n")
    fake_shell.on("virsh", "define")
    app_conf = tmp_path / "boxman.yml"
    app_conf.write_text("runtime: local\n")

    assert _run_cli(["--boxman-conf", str(app_conf), "import-image",
                     "--uri", f"file://{manifest}", "--name", "vm1",
                     "--directory", str(dst), *level]) == 0

    _outcome(printed.readouterr().out, level, "Successfully imported VM 'vm1'")
    assert (dst / "vm1" / "disk.qcow2").exists()


@pytest.mark.parametrize("args,line", [
    ([], f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
         f"and running"),
    (["--expected-ip", "192.168.50.10", "--restore-after"],
     f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) and "
     f"running; ssh answers at 192.168.50.10; boot order back to [hd]"),
    # nothing to restart: it is started as without the flag, and never shut
    # down (a ``virsh shutdown`` is given no answer)
    (["--restart"],
     f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
     f"and running"),
], ids=["start", "wait-and-restore", "restart-a-shut-off-one"])
@LEVELS
def test_pxe_boot_says_what_it_did(
        tmp_path, printed, fake_shell, monkeypatch, level, args, line):
    """node01 is shut off, and starts; the session says that itself."""
    defined = []
    fake_shell.on("virsh", "dumpxml", stdout=(
        f"<domain><name>{VM}</name><os><type>hvm</type><boot dev='hd'/></os>"
        f"</domain>"))
    fake_shell.on("virsh", "define",
                  does=lambda call: defined.append(Path(call.argv[-1]).read_text()))
    fake_shell.on("virsh", "domstate", does=_in_turn("shut off", "running"))
    fake_shell.on("virsh", "list")
    fake_shell.on("virsh", "start")
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: contextlib.nullcontext())

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *args, *level]) == 0

    _outcome(printed.readouterr().out, level, f"vm {VM} started successfully", line)
    assert [re.findall(r"<boot dev=.(\w+).", xml) for xml in defined] == (
        [["network", "hd"], ["hd"]] if "--restore-after" in args
        else [["network", "hd"]])


@LEVELS
def test_pxe_boot_reads_virsh_in_english_on_a_german_host(
        tmp_path, printed, fake_shell, monkeypatch, level):
    """node01 is shut off on a host whose libvirt speaks German: virsh says
    ``ausgeschaltet`` unless boxman asks it in English. pxe-boot read that
    as a VM that is not shut off, left it as it was and exited 0, its line
    saying it ``is ausgeschaltet``; it starts it now, as on any host."""
    defined = []
    _node01(fake_shell, defined, ["shut off"], ["shut off", "running"])
    not_english = lambda call: not virsh_in_english(call)  # noqa: E731
    fake_shell.on("virsh", "list", "--all", when=not_english,
                  stdout=in_german(_listed("shut off")))
    fake_shell.on("virsh", "domstate", when=not_english, stdout="ausgeschaltet\n")
    fake_shell.on("virsh", "start")
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: contextlib.nullcontext())

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *level]) == 0

    _outcome(printed.readouterr().out, level, f"vm {VM} started successfully",
             f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
             f"and running")
    assert _steps(fake_shell) == ["define", "start"]
    assert all(virsh_in_english(call) for call in fake_shell.runs("virsh"))


#: what ``virsh list --all`` prints with node01 running
RUNNING = (" Id   Name                         State\n"
           "---------------------------------------------\n"
           f" 3    {VM}   running\n")


@LEVELS
def test_pxe_boot_sets_a_running_vm_for_its_next_start(
        tmp_path, printed, fake_shell, level):
    """node01 is running, and no --restart: it is not restarted, so nothing
    boots from the network now. The line says the order waits for its next
    start, and how to boot it now. Nothing stops or starts it: a ``virsh
    shutdown``, ``start`` or ``domstate`` would fail the test, as they are
    given no answer."""
    defined = []
    fake_shell.on("virsh", "list", "--all", stdout=RUNNING)
    fake_shell.on("virsh", "dumpxml", stdout=(
        f"<domain><name>{VM}</name><os><type>hvm</type><boot dev='hd'/></os>"
        f"</domain>"))
    fake_shell.on("virsh", "define",
                  does=lambda call: defined.append(Path(call.argv[-1]).read_text()))

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *level]) == 0

    _outcome(printed.readouterr().out, level,
             f"pxe-boot: vm '{VM}' is running and was not restarted: its boot "
             f"order is set to [network, hd], which takes effect at its next "
             f"start from shut off, not at a reboot; to boot it from the "
             f"network now, run 'boxman pxe-boot --vm {VM} --restart'")
    assert [re.findall(r"<boot dev=.(\w+).", xml) for xml in defined] == [
        ["network", "hd"]]


@pytest.mark.parametrize("args,again", [
    (["--expected-ip", "192.168.50.10"],
     "--expected-ip 192.168.50.10 --wait-timeout 600"),
    (["--expected-ip", "192.168.50.10", "--wait-timeout", "60", "--restore-after"],
     "--expected-ip 192.168.50.10 --wait-timeout 60 --restore-after"),
], ids=["wait", "wait-and-restore"])
def test_pxe_boot_will_not_wait_on_a_running_vm(
        tmp_path, printed, fake_shell, args, again):
    """It would not boot from the network, and ssh would answer from the
    system already on it, then the order went back to [hd]: exit 0, and no
    install. Refused, before the boot order is touched."""
    fake_shell.on("virsh", "list", "--all", stdout=RUNNING)

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *args]) == 2

    assert printed.readouterr().out == (
        f"ERROR: pxe-boot: vm '{VM}' is running, and pxe-boot restarts it "
        f"only with --restart, so it would not boot from the network and "
        f"--expected-ip would reach the system already on it; nothing was "
        f"changed: to boot it from the network now, run 'boxman pxe-boot --vm "
        f"{VM} {again} --restart'\n")
    # its state was asked, and nothing else was run
    assert fake_shell.calls == fake_shell.runs("virsh", "list", "--all")
    assert len(fake_shell.calls) == 1


def _listed(state: str) -> str:
    """What ``virsh list --all`` prints with node01 in *state*."""
    return (" Id   Name                         State\n"
            "---------------------------------------------\n"
            f" {'-' if state == 'shut off' else '3'}    {VM}   {state}\n")


#: node01's XML: the boot order pxe-boot sets, and the agent channel the
#: clock of a resumed or restored guest is read through
NODE01 = (f"<domain><name>{VM}</name><os><type>hvm</type><boot dev='hd'/></os>"
          "<devices><channel type='unix'><source mode='bind'/>"
          "<target type='virtio' name='org.qemu.guest_agent.0' state='connected'/>"
          "</channel></devices></domain>")


def _node01(fake_shell, defined: list[str], listed, states=(), saved=("",)) -> None:
    """node01 as libvirt has it. ``virsh list --all`` lists it in each state
    of *listed* in turn, ``domstate`` says each of *states* in turn (with
    none, it is given no answer), and ``list --all --with-managed-save
    --name`` prints each of *saved* in turn: its name while it holds a
    managed save. Its order is set, a ``virsh define`` keeps the XML in
    *defined*, and its clock already reads the host's. ``shutdown``,
    ``resume``, ``start`` and ``destroy`` are the test's to answer."""
    fake_shell.on("virsh", "list", "--all", does=_in_turn(*map(_listed, listed)))
    fake_shell.on("virsh", "list", "--all", "--with-managed-save", "--name",
                  does=_in_turn(*saved))
    fake_shell.on("virsh", "dumpxml", stdout=NODE01)
    fake_shell.on("virsh", "define",
                  does=lambda call: defined.append(Path(call.argv[-1]).read_text()))
    if states:
        fake_shell.on("virsh", "domstate", does=_in_turn(*states))
    fake_shell.on("virsh", "domtime", does=lambda call: f"Time: {int(time.time())}\n")


def _running_node01(fake_shell, defined: list[str], *states: str) -> None:
    """node01 is running; ``domstate`` says *states* in turn."""
    _node01(fake_shell, defined, ["running"], states)


def _steps(fake_shell) -> list[str]:
    """The virsh commands that changed node01, in the order they ran."""
    return [word for call in fake_shell.runs("virsh") for word in call.argv
            if word in ("define", "resume", "shutdown", "destroy", "start")]


@pytest.mark.parametrize("args,line", [
    ([], f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
         f"and restarted"),
    (["--expected-ip", "192.168.50.10", "--restore-after"],
     f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) and "
     f"restarted; ssh answers at 192.168.50.10; boot order back to [hd]"),
], ids=["restart", "restart-wait-and-restore"])
@LEVELS
def test_pxe_boot_restarts_a_running_vm_with_restart(
        tmp_path, printed, fake_shell, monkeypatch, level, args, line):
    """node01 is running, and --restart is given: its order is set, it is
    shut down, then started, so it boots from the network now; with
    --expected-ip that is what ssh is waited for. It used to be no option:
    pxe-boot left a running VM running, and refused it with
    --expected-ip."""
    defined = []
    # shutdown_and_wait: running, then shut off; start_vm: shut off, then
    # running
    _running_node01(fake_shell, defined,
                    "running", "shut off", "shut off", "running")
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "start")
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: contextlib.nullcontext())

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, "--restart",
                     *args, *level]) == 0

    _outcome(printed.readouterr().out, level, f"vm {VM} started successfully", line)
    assert [re.findall(r"<boot dev=.(\w+).", xml) for xml in defined] == (
        [["network", "hd"], ["hd"]] if args else [["network", "hd"]])
    # the order was set before it went down, and it went down before the start
    assert _steps(fake_shell)[:3] == ["define", "shutdown", "start"]


#: node01 paused (``control suspend``) or saved (``down``, ``control
#: save``: listed shut off, holding a managed save): what ``virsh list
#: --all`` lists, what ``--with-managed-save`` prints, what the line calls
#: it, and when its new order takes effect
PAUSED_OR_SAVED = pytest.mark.parametrize("listed,saved,what,effect", [
    ("paused", "", "paused",
     "at its next start from shut off, not at a reboot"),
    ("shut off", VM, "saved (a start would restore its managed save)",
     "at its next cold boot, not when its managed save is restored"),
], ids=["paused", "saved"])


@PAUSED_OR_SAVED
@LEVELS
def test_pxe_boot_leaves_a_paused_or_saved_vm_as_it_is(
        tmp_path, printed, fake_shell, level, listed, saved, what, effect):
    """node01 is paused or saved, and no --restart: a start would not boot
    it from the network (libvirt refuses to start a paused domain, and
    restores a saved one), so it is left as a running one is, with the
    same advice. A paused one used to be started all the same: a traceback
    and "failed to start VM", exit 2. A saved one was restored, the system
    on it back, and the line said it was set to boot from the network and
    running. A ``virsh start``, ``resume`` or ``domstate`` would fail the
    test, as they are given no answer."""
    defined = []
    _node01(fake_shell, defined, [listed], saved=[saved])

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *level]) == 0

    _outcome(printed.readouterr().out, level,
             f"pxe-boot: vm '{VM}' is {what} and was not restarted: its boot "
             f"order is set to [network, hd], which takes effect {effect}; to "
             f"boot it from the network now, run 'boxman pxe-boot --vm {VM} "
             f"--restart'")
    assert [re.findall(r"<boot dev=.(\w+).", xml) for xml in defined] == [
        ["network", "hd"]]
    assert _steps(fake_shell) == ["define"]


@PAUSED_OR_SAVED
def test_pxe_boot_will_not_wait_on_a_paused_or_saved_vm(
        tmp_path, printed, fake_shell, listed, saved, what, effect):
    """With --expected-ip and no --restart, a paused or saved VM is refused
    as a running one is, before anything is changed."""
    _node01(fake_shell, [], [listed], saved=[saved])

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM,
                     "--expected-ip", "192.168.50.10"]) == 2

    assert printed.readouterr().out == (
        f"ERROR: pxe-boot: vm '{VM}' is {what}, and pxe-boot restarts it only "
        f"with --restart, so it would not boot from the network and "
        f"--expected-ip would reach the system already on it; nothing was "
        f"changed: to boot it from the network now, run 'boxman pxe-boot --vm "
        f"{VM} --expected-ip 192.168.50.10 --wait-timeout 600 --restart'\n")
    # its state was asked, and nothing else was run
    assert all(call.argv[call.argv.index("-c") + 2] == "list"
               for call in fake_shell.calls)


@pytest.mark.parametrize("listed,saved,states,steps,starts", [
    # resume_vm: paused, then running; shutdown_and_wait: running, then
    # shut off; start_vm: shut off, then running
    ("paused", [""], ["paused", "running", "running", "shut off", "shut off",
                      "running"],
     ["define", "resume", "shutdown", "start"], 1),
    # start_vm restores it: shut off, then running; then as a running one.
    # It holds the save until that start.
    ("shut off", [VM, VM, ""], ["shut off", "running", "running", "shut off",
                                "shut off", "running"],
     ["define", "start", "shutdown", "start"], 2),
], ids=["paused", "saved"])
@LEVELS
def test_pxe_boot_restarts_a_paused_or_saved_vm_with_restart(
        tmp_path, printed, fake_shell, level, listed, saved, states, steps,
        starts):
    """With --restart, a paused VM is resumed and a saved one restored, so
    that it shuts down cleanly, as a running one does; then it is started,
    and boots from the network. A paused one used to end in a traceback and
    "failed to start VM"; a saved one came back as it was."""
    defined = []
    _node01(fake_shell, defined, [listed], states, saved)
    for word in ("resume", "shutdown", "start"):
        fake_shell.on("virsh", word)
    # when its managed save was written: not known
    fake_shell.on("stat")

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, "--restart",
                     *level]) == 0

    _outcome(printed.readouterr().out, level,
             *[f"vm {VM} started successfully"] * starts,
             f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
             f"and restarted")
    assert _steps(fake_shell) == steps


def test_pxe_boot_restart_forces_off_a_paused_vm_that_will_not_resume(
        tmp_path, printed, fake_shell, monkeypatch):
    """node01 is paused and will not resume: the shutdown it ignores is
    forced off once its timeout runs out, as for a running one, and it is
    started."""
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    _node01(fake_shell, [], ["paused"])
    state = {"now": "paused"}
    fake_shell.on("virsh", "domstate", does=lambda call: state["now"] + "\n")
    fake_shell.on("virsh", "resume", stderr="error: Failed to resume domain",
                  code=1)
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "destroy", does=lambda call: state.update(now="shut off"))
    fake_shell.on("virsh", "start", does=lambda call: state.update(now="running"))

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM,
                     "--restart"]) == 0

    assert printed.readouterr().out.splitlines()[-1] == (
        f"pxe-boot: vm '{VM}' set to boot from the network ([network, hd]) "
        f"and restarted")
    assert _steps(fake_shell) == ["define", "resume", "shutdown", "destroy",
                                  "start"]


def test_pxe_boot_restart_that_cannot_shut_it_down(
        tmp_path, printed, fake_shell, monkeypatch):
    """node01 ignores the shutdown, and is not forced off either: it is
    not started, and the run ends in one line with exit 2 saying the state
    it is in, and that its order waits for its next start from shut off."""
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    # nothing is waited for: an ssh poll would be of the system on it
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: pytest.fail("ssh was waited for"))
    defined = []
    _running_node01(fake_shell, defined, "running")
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "destroy", stderr="error: Failed to destroy domain",
                  code=1)

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, "--restart",
                     "--expected-ip", "192.168.50.10"]) == 2

    assert printed.readouterr().out.splitlines()[-1] == (
        f"ERROR: pxe-boot: vm '{VM}' could not be shut down, so it was not "
        f"restarted: it is running, its boot order set to [network, hd], "
        f"which takes effect at its next start from shut off")
    assert fake_shell.runs("virsh", "start") == []
    assert len(fake_shell.runs("virsh", "destroy")) == 1


def test_pxe_boot_restart_that_does_not_start_it_again(
        tmp_path, printed, fake_shell):
    """node01 shuts down, and libvirt refuses to start it: one line, exit
    2, saying it is shut off now. Not the shut-off VM's "failed to start",
    which would not say pxe-boot shut it down."""
    defined = []
    _node01(fake_shell, defined, ["running", "shut off"],
            ["running", "shut off", "shut off"])
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "start", stderr="error: Failed to start domain",
                  code=1)

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM,
                     "--restart"]) == 2

    assert printed.readouterr().out.splitlines()[-1] == (
        f"ERROR: pxe-boot: vm '{VM}' was shut down to restart it and did not "
        f"start again: it is shut off, its boot order set to [network, hd]")
    assert len(fake_shell.runs("virsh", "shutdown")) == 1


def test_pxe_boot_restart_of_a_saved_vm_that_does_not_restore(
        tmp_path, printed, fake_shell):
    """node01 is saved, and libvirt will not restore it: it is not shut
    down or started again, and the line says it is still saved."""
    _node01(fake_shell, [], ["shut off"], ["shut off"], [VM])
    fake_shell.on("virsh", "start", stderr="error: Failed to start domain",
                  code=1)
    fake_shell.on("stat")

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM,
                     "--restart"]) == 2

    assert printed.readouterr().out.splitlines()[-1] == (
        f"ERROR: pxe-boot: vm '{VM}' holds a managed save that did not "
        f"restore, so it was not restarted: it is saved (a start would restore "
        f"its managed save), its boot order set to [network, hd], which takes "
        f"effect at its next cold boot")
    assert _steps(fake_shell) == ["define", "start"]


@pytest.mark.parametrize("args,listed,states,line", [
    # start_vm: shut off, then paused
    ([], ["shut off", "paused"], ["shut off", "paused"],
     f"pxe-boot: failed to start VM '{VM}': it is paused"),
    # shutdown_and_wait: running, then shut off; start_vm: shut off, then
    # paused
    (["--restart"], ["running", "paused"],
     ["running", "shut off", "shut off", "paused"],
     f"pxe-boot: vm '{VM}' was shut down to restart it and did not start "
     f"again: it is paused, its boot order set to [network, hd]"),
], ids=["start", "restart"])
def test_pxe_boot_says_the_state_of_a_vm_that_did_not_start(
        tmp_path, printed, fake_shell, args, listed, states, line):
    """libvirt starts node01, and it comes up paused, so the session says
    it did not start. The line says the state it is in: the restart's used
    to say it is shut off, and the plain start's said nothing of it."""
    _node01(fake_shell, [], listed, states)
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "start")

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM, *args]) == 2

    assert printed.readouterr().out.splitlines()[-1] == f"ERROR: {line}"


def test_pxe_boot_failed_start_whose_state_cannot_be_read(
        tmp_path, printed, fake_shell):
    """node01 does not start, and libvirt cannot be asked its state after:
    the line is still the failed start's, and says its state could not be
    read, not the failed query's."""
    _node01(fake_shell, [], ["shut off"], ["shut off"])
    listings = iter([_listed("shut off")])
    fake_shell.on("virsh", "list", "--all", does=lambda call: next(
        listings, None) or Answer(
            stderr="error: failed to connect to the hypervisor", code=1))
    fake_shell.on("virsh", "start", stderr="error: Failed to start domain",
                  code=1)

    assert _run_cli([*_conf(tmp_path), "pxe-boot", "--vm", VM]) == 2

    assert printed.readouterr().out.splitlines()[-1] == (
        f"ERROR: pxe-boot: failed to start VM '{VM}': its state could not be "
        f"read")
