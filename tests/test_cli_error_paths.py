"""
A command that cannot do what it was asked ends in one line and exit 2,
having done nothing: ``main()`` reports a
:class:`~boxman.exceptions.BoxmanError` so. It does not end in a traceback
and exit 1, and it does not log an error and exit 0.

* ``boxman ssh`` with no VM named and no ``GATEWAYHOST``, as on any machine
  before the first ``up``, ended in a ``RuntimeError`` traceback; a name that
  could not be a host's, or an id ``boxman ps`` does not show, in a
  ``ValueError`` one.
* ``boxman netlab deploy|destroy|inspect|ssh`` on a project with no lab (no
  ``containerlab:`` block, or ``enabled: false``) logged an error and exited
  0, and so did ``netlab destroy`` without containerlab on ``PATH``, which
  destroyed nothing. ``netlab deploy`` and ``inspect`` without it, and
  ``netlab ssh`` of a node the lab does not have, ended in a traceback.
* ``boxman snapshot log --json`` with no snapshot printed nothing, which is
  not JSON: it prints ``[]``, the list of rows with no row in it. What it
  logs goes to stderr, as every ``--json`` mode's does.
* A network adapter without ``network_source`` passed every check, and
  ``up``, ``provision`` and ``update`` failed each VM it was on with a
  ``KeyError`` once the VM had been cloned. It is refused before anything is
  made. One without ``link_state`` failed the same way: its link is up, as
  libvirt's is when the interface has no ``<link>``.
* ``workspace.env_file`` naming a file that is not there ended ``ssh`` and
  ``run`` in a ``FileNotFoundError`` traceback, and one that bash cannot
  source in a ``RuntimeError`` one. Both are refused, naming the key.
* A ``containerlab:`` block without ``lab_name`` ended every ``netlab``
  verb, and ``deprovision``, in a ``ValueError`` traceback, and a
  ``startup-config: *.j2`` that is not there ended ``netlab deploy`` in a
  ``FileNotFoundError`` one, ``up`` and ``provision`` once the VMs were
  made. Both are refused before anything runs; ``deprovision`` skips the
  lab, as it does without containerlab.
* ``netlab inspect`` printed ``{}`` and exited 0 when ``containerlab
  inspect`` failed, and ``netlab destroy`` exited 0 when ``containerlab
  destroy`` did: each ends in one line with what containerlab said, but
  for a lab that is already gone, which is nothing to destroy.
* ``--vms`` naming no VM of the project selected nothing, and the command
  did nothing and exited 0 (``snapshot log --json --vms nope`` printed
  ``[]``); an unknown ``--cluster`` ended ``control`` in a ``ValueError``
  traceback. Both are refused.
* ``run <task>`` on a project with no ``tasks:`` logged its error and exited
  1: it is a ``ConfigError``, exit 2.
* A relative ``workspace.env_file`` was sourced from the directory ``ssh``
  and ``run`` were started in, but boxman writes its generated ``env.sh``
  to it under ``workspace.path``: from anywhere else, it was not found,
  even after ``up``. It is read where it is written, and a file boxman
  writes that is not there yet says when it is written.
* A ``--boxman-conf`` naming a file that is not there, a directory, a file
  this user may not read or one that is not text ended every verb that
  reads it in a ``FileNotFoundError``, ``PermissionError`` or
  ``UnicodeDecodeError`` traceback, and so did a directory where the
  default ``boxman.yml`` belongs. A ``--conf`` that is a directory, may not
  be read or is not text did the same; one that is not there was already
  refused. Each is refused naming the file.
* Steps of the setup that cannot be taken logged their line and called
  ``sys.exit(2)`` where they were met, outside ``main()``: ``storage
  pools`` with no project under the docker runtime, ``import-image`` of a
  manifest it cannot read, a provider that does not run under the runtime
  and one boxman does not know. ``snapshot log`` silences the log for its
  whole run, so it said nothing of the last two. Each raises a
  ``BoxmanError`` now, which ``main()`` reports, ``snapshot log``
  included.
* A provider the docker runtime does not run (docker-compose, virtualbox)
  was refused once the runtime had been given the project's workdirs, which
  were made, and started: the libvirt container ran for a project that
  could not use it. It is refused before either.
* ``storage pools`` with no project under the docker runtime read
  ``boxman.yml``, or made it, before it was refused; only ``--runtime``
  decides it. It is refused before.
* A provider boxman does not know, and a session that refuses its own
  config (``guest_clock_wait``), were refused once the docker runtime had
  been given the workdirs and started. They are refused before, and so is
  a sub-command that needs a capability no selected cluster's provider has.
* The projects cache's directory was made as the setup began, so every
  refusal of the setup left one behind. It is made when the cache is
  written. With no ``boxman.yml`` at its default place, the default was
  written there as the app config was read, before a provider, a session
  or a capability was refused: it is written once they have been.
* A sub-command's own refusals of its arguments came, under the docker
  runtime, once the container had been started and the workdirs made for
  it: ``--vms`` or ``--cluster`` naming what the project has not,
  ``snapshot delete`` with no ``--name``, ``control finish-install`` with no
  install to finish, ``snapshot take`` into a directory the container does
  not see. They come before either (``Verb.precheck``).
* ``provision``, ``up`` and ``update`` check the config before they make
  anything (a cluster's workdir, an adapter's network, clone identity, the
  guest OS, a snapshot directory, a ``files:`` key, the lab's name): under
  the docker runtime that was once the container had been started and the
  workdirs made for it. Each is checked before, once, so what one of them
  warns of is said once. Whether a file ``provision`` writes can be written
  is still asked after the start, which makes the workdirs, or repairs them.
* What the docker-compose generator refuses (a box with no image, a network
  the cluster has not, a volume at a relative path, a shared network with no
  subnet, a readiness timeout that is no number, two clusters of one compose
  project) was found as each cluster was brought up: on a first ``up`` once
  the project was registered and its files written, on a mixed project once
  its VMs were made, on a project that is there once the files and bridges
  were. It is checked with ``provision``'s and ``up``'s other checks.
* The ``netlab`` verbs refused a project with no lab, a lab with no name, a
  ``startup-config`` template that is not there and a node the lab has not
  once the docker runtime had been started. They refuse them before.
* A cluster with no workdir (its own, or one under ``workspace.path``)
  ended the verbs that act on its VMs in a ``KeyError`` traceback, and
  ``deprovision`` in a line saying ``KeyError: 'workdir'`` once it had
  listed them. They refuse it, naming the cluster, as ``provision`` does.
* A VM with no ``base_image`` to clone from, and an ISO-boot VM with no
  cdrom to boot or one naming no ``isos:`` entry, were refused by
  ``provision`` once the project was registered and its templates built,
  so the provision of the corrected config needed ``--force``; by
  ``update`` only for a VM it added, once the networks were reconciled, and
  never by a dry run. They are refused with ``provision``'s and
  ``update``'s other checks. A VM that boots from an ISO or the network
  needs none, and ``up`` on a project that is there clones nothing. An
  ISO-boot VM whose first cdrom gives a ``source:`` and a ``name:`` was
  refused for the name, which is only a label there: it is not.
* Any other ``cdroms:`` entry that named no ``isos:`` entry and gave no
  ``source:`` (a cloned VM's, an ISO boot's second) was refused only as its
  VM was made: by ``provision`` once the project was registered, so the
  provision of the corrected config needed ``--force``; by ``update`` once
  the networks were reconciled, as the failure of a VM already there, and
  never by a dry run of a VM to add. It is refused with ``provision``'s and
  ``update``'s other checks, for every VM. So is an ``isos:`` entry a cdrom
  names that gives no ``uri``, an ISO boot's first included, which was met
  the same way under the local runtime; under the docker runtime a VM that
  names an ``isos:`` entry is still refused for the runtime first.
* ``netlab ssh`` only prints a node's ssh command, which the lab and its
  arguments decide, yet it was set up as a verb that works: a default
  ``boxman.yml`` was written, one named that is not there refused it, a
  provider the runtime does not run refused it, and under the docker
  runtime the container was started and the workdirs made for it. It is
  given only the project, as ``ssh`` is.

Each runs through ``main()``. Every command boxman runs succeeds and prints
nothing, unless a test says otherwise.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from boxman.exceptions import (
    CapabilityError,
    ConfigError,
    ImageImportError,
    ProvisionError,
    SnapshotError,
)
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.session import LibVirtSession
from conftest import _run_cli
from test_no_projects_cache import printed  # noqa: F401 - a fixture

PROJECT = """\
project: pairs
workspace:
  path: {ws}
provider:
  libvirt:
    use_sudo: false
clusters:
  c1:
    workdir: {ws}/c1
    base_image: some-template
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
      mgmt:
        network: 10.77.0.0/24
    vms:
      vm01:
        hostname: vm01
        network_adapters:
{adapters}
"""
#: the adapter the docs show
ADAPTER = """\
          - name: adapter_1
            link_state: up
            network_source: mgmt"""
NETWORK = "bprj__pairs__bprj__clstr__c1__clstr__mgmt"
LAB = """\
containerlab:
  enabled: {enabled}
  lab_name: lab1
  topology:
    nodes:
      sw1:
        kind: linux
        image: alpine
"""
NO_LAB = "no 'containerlab:' block in conf.yml (or enabled: false)"
#: a project with a docker-compose cluster only: boxes, no VM
COMPOSE_ONLY = """\
version: '2.0'
project: pairs
workspace:
  path: {ws}
clusters:
  c1:
    provider: docker-compose
    workdir: {ws}/c1
    boxes:
      web:
        image: debian:12
"""


@pytest.fixture
def project(tmp_path, monkeypatch, fake_shell):
    """Write the project's ``conf.yml`` -- with *adapters* as vm01's, and
    *extra* after the rest -- and return its path."""
    fake_shell.on(when=lambda call: True)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.delenv("GATEWAYHOST", raising=False)
    monkeypatch.chdir(tmp_path)

    def write(adapters: str = ADAPTER, extra: str = "") -> Path:
        path = tmp_path / "conf.yml"
        path.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=adapters)
                        + extra)
        return path
    return write


def _errors(captured_logs) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno >= logging.ERROR]


class TestSsh:

    def test_no_vm_and_no_gatewayhost(self, project, fake_shell, captured_logs):
        """Before the first ``up`` the workspace has no env.sh to give a
        GATEWAYHOST: a bare ``boxman ssh`` says what to do instead."""
        conf = project()

        assert _run_cli(["--conf", str(conf), "ssh"]) == 2

        assert _errors(captured_logs) == [
            "no VM name given and GATEWAYHOST is not set in the workspace "
            "environment: name a VM (`boxman ssh <vm>`), or run `boxman up` "
            "first, which writes the workspace's env.sh"]
        assert not fake_shell.runs("ssh")

    def test_a_bare_ssh_goes_to_gatewayhost(self, project, fake_shell,
                                            monkeypatch):
        monkeypatch.setenv("GATEWAYHOST", "c1_vm01")
        conf = project()

        assert _run_cli(["--conf", str(conf), "ssh"]) == 0

        assert fake_shell.ran("ssh").argv[-1] == "c1_vm01"

    def test_a_name_no_host_has(self, project, fake_shell, captured_logs):
        conf = project()

        assert _run_cli(["--conf", str(conf), "ssh", "vm01;id"]) == 2

        assert _errors(captured_logs) == [
            "unsafe vm/host name 'vm01;id': must match ^[A-Za-z0-9_.-]+$"]
        assert not fake_shell.runs("ssh")

    def test_an_id_ps_does_not_show(self, project, fake_shell, captured_logs):
        conf = project()

        assert _run_cli(["--conf", str(conf), "ssh", "7"]) == 2

        assert _errors(captured_logs) == ["VM id 7 out of range (0-0)"]
        assert not fake_shell.runs("ssh")

    def test_an_id_on_a_project_with_no_vm(self, project, fake_shell,
                                           captured_logs, tmp_path):
        """A docker-compose-only project has boxes, no VM: an id is none of
        them (its range used to read ``(0--1)``)."""
        project()
        conf = tmp_path / "conf.yml"
        conf.write_text(COMPOSE_ONLY.format(ws=tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "ssh", "0"]) == 2

        assert _errors(captured_logs) == ["VM id 0: this project has no VMs"]
        assert not fake_shell.runs("ssh")


class TestNetlab:

    VERBS = [["deploy"], ["destroy"], ["inspect"], ["ssh", "sw1"]]

    @pytest.mark.parametrize("verb", VERBS, ids=" ".join)
    @pytest.mark.parametrize("lab", ["", LAB.format(enabled="false")],
                             ids=["no block", "enabled false"])
    def test_a_project_with_no_lab(self, project, fake_shell, captured_logs,
                                   verb, lab):
        conf = project(extra=lab)

        assert _run_cli(["--conf", str(conf), "netlab", *verb]) == 2

        assert _errors(captured_logs) == [NO_LAB]
        assert fake_shell.calls == []

    def test_ssh_prints_the_nodes_ssh_command(self, project, capsys):
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", "ssh", "sw1"]) == 0

        assert capsys.readouterr().out == "ssh admin@clab-lab1-sw1\n"

    @pytest.mark.parametrize("app_config", [
        [], ["--boxman-conf", "{tmp}/nowhere/boxman.yml"]],
        ids=["the-default-path", "a-path-with-nothing-there"])
    @pytest.mark.parametrize("runtime", ["docker", "local"])
    def test_ssh_starts_nothing(self, tmp_path, fake_shell, captured_logs,
                                capsys, starts, runtime, app_config):
        """The command is the lab's and the arguments': containerlab's
        containers are on this host, whatever the runtime, and are reached
        by their names. Under the docker runtime the container was started,
        and the workdirs made for it, only to print it; under either a
        default boxman.yml was written, and a boxman.yml named that is not
        there refused it. No command is answered: none may run."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=ws, adapters=ADAPTER)
                        + LAB.format(enabled="true"))

        assert _run_cli([
            "--conf", str(conf), "--runtime", runtime,
            *(word.format(tmp=tmp_path) for word in app_config),
            "netlab", "ssh", "sw1", "--user", "u"]) == 0

        assert capsys.readouterr().out == "ssh u@clab-lab1-sw1\n"
        assert _errors(captured_logs) == []
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()
        assert not _default_app_config().exists()

    def test_ssh_asks_no_provider(self, tmp_path, fake_shell, captured_logs,
                                  capsys, starts):
        """A provider that does not run under the runtime has no part in
        the command: it was refused all the same."""
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER)
                        .replace("  libvirt:\n", "  virtualbox:\n")
                        + LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "--runtime", "docker",
                         "netlab", "ssh", "sw1"]) == 0

        assert capsys.readouterr().out == "ssh admin@clab-lab1-sw1\n"
        assert _errors(captured_logs) == []
        assert fake_shell.calls == []
        assert starts == []

    @pytest.mark.parametrize("node,error", [
        ("nope", "node 'nope' not declared in lab 'lab1'"),
        ("", "missing required argument: node name"),
    ], ids=["a node the lab does not have", "no node"])
    def test_ssh_of_no_node_of_the_lab(self, project, captured_logs, capsys,
                                       node, error):
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", "ssh", node]) == 2

        assert _errors(captured_logs) == [error]
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("verb", ["deploy", "destroy", "inspect"])
    def test_without_containerlab(self, project, fake_shell, captured_logs,
                                  monkeypatch, verb):
        """``destroy`` goes on with its own teardown when containerlab is
        gone; ``netlab destroy`` has nothing else to do, and did nothing."""
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: (
            None if name == "containerlab" else which(name, *args, **kwargs)))
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", verb]) == 2

        [error] = _errors(captured_logs)
        assert error.startswith(
            "missing required tool(s) on PATH: containerlab.")
        assert fake_shell.calls == []


class TestSnapshotLogJson:

    def test_no_snapshot_is_an_empty_list(self, project, printed):  # noqa: F811
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log", "--json"]) == 0

        out = printed.readouterr().out
        assert json.loads(out) == []

    def test_a_snapshot_is_a_row_of_that_list(self, project, printed,  # noqa: F811
                                              monkeypatch):
        """What an empty log is the empty one of."""
        monkeypatch.setattr(LibVirtSession, "snapshot_log_data", lambda _s, vm: {
            "chain": [{"name": "s1", "description": "d", "parent": None,
                       "depth": 0, "creation_time": "2026-12-12 10:00:00"}],
            "current": "s1"})
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log", "--json"]) == 0

        rows = json.loads(printed.readouterr().out)
        assert [row["name"] for row in rows] == ["s1"]

    def test_its_error_is_on_stderr(self, project, printed):  # noqa: F811
        conf = project(extra="version: '9'\n")

        assert _run_cli(["--conf", str(conf), "snapshot", "log", "--json"]) == 2

        out, err = printed.readouterr()
        assert out == ""
        assert "unsupported config version: '9'" in err


class TestSnapshotLogText:
    """``snapshot log`` silences the logger for the whole verb and prints
    its rows: with no snapshot it says so, printed too."""

    def test_no_snapshot_is_said_once(self, project, printed):  # noqa: F811
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log"]) == 0

        assert printed.readouterr().out == "(no snapshots)\n"

    def test_the_json_of_no_snapshot_is_only_the_list(
            self, project, printed):  # noqa: F811
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log", "--json"]) == 0

        assert printed.readouterr().out == "[]\n"

    def test_a_snapshot_is_its_row_alone(self, project, printed,  # noqa: F811
                                         monkeypatch):
        monkeypatch.setattr(LibVirtSession, "snapshot_log_data", lambda _s, vm: {
            "chain": [{"name": "s1", "description": "d", "parent": None,
                       "depth": 0, "creation_time": "2026-12-12 10:00:00"}],
            "current": "s1"})
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log"]) == 0

        assert printed.readouterr().out == (
            '* s1  2026-12-12 10:00:00  "d"  [c1_vm01]  ← current\n')


class TestNetworkAdapters:

    @pytest.fixture
    def made(self, fake_shell, tmp_path):
        """Each command that makes something records it in a file: the clone
        and the VM's configuration run in worker processes, whose commands
        the fake answers there but does not record here. Return the list of
        what was made."""
        log = tmp_path / "made.log"

        def record(call):
            with open(log, "a") as fobj:
                fobj.write(" ".join(call.argv) + "\n")
        for words in (("virsh", "net-define"), ("virsh", "pool-define-as"),
                      ("virt-clone",), ("virsh", "attach-device")):
            fake_shell.on(*words, does=record)
        return lambda: log.read_text().splitlines() if log.exists() else []

    @pytest.mark.parametrize("verb", ["provision", "up", "update"])
    def test_one_without_network_source_is_refused_before_anything_is_made(
            self, project, captured_logs, made, verb):
        conf = project(adapters="          - name: adapter_1\n"
                                "            link_state: up")

        assert _run_cli(["--conf", str(conf), verb]) == 2

        assert _errors(captured_logs) == [
            "invalid network adapter configuration: "
            "c1.vms.vm01.network_adapters[0] ('adapter_1') has no "
            "network_source, the network it attaches to"]
        assert made() == []

    @pytest.mark.parametrize("adapters,problem", [
        ("          - network: mgmt",
         "c1.vms.vm01.network_adapters[0] has no network_source, the network "
         "it attaches to (the key is network_source, not network)"),
        ("          - network_source:",
         "c1.vms.vm01.network_adapters[0] has no network_source, the network "
         "it attaches to"),
        ("          - network_source: [mgmt]",
         "c1.vms.vm01.network_adapters[0] has network_source ['mgmt'], which "
         "is not a network's name"),
        ("          - mgmt",
         "c1.vms.vm01.network_adapters[0] must be a mapping with a "
         "network_source, got 'mgmt'"),
        ("          network_source: mgmt",
         "c1.vms.vm01.network_adapters must be a list of adapters, got dict"),
    ], ids=["network instead", "empty", "not a name", "not a mapping",
            "not a list"])
    def test_what_names_no_network(self, project, captured_logs, made,
                                   adapters, problem):
        conf = project(adapters=adapters)

        assert _run_cli(["--conf", str(conf), "provision"]) == 2

        assert _errors(captured_logs) == [
            f"invalid network adapter configuration: {problem}"]
        assert made() == []

    @pytest.mark.parametrize("verb", ["provision", "up", "update"])
    def test_a_link_state_libvirt_has_not_is_refused_before_anything_is_made(
            self, project, captured_logs, made, verb):
        conf = project(adapters="          - name: adapter_1\n"
                                "            link_state: upp\n"
                                "            network_source: mgmt")

        assert _run_cli(["--conf", str(conf), verb]) == 2

        assert _errors(captured_logs) == [
            "invalid network adapter configuration: "
            "c1.vms.vm01.network_adapters[0] ('adapter_1') has link_state "
            "'upp'; it must be 'up' or 'down'"]
        assert made() == []

    @pytest.mark.parametrize("written,read", [
        ("UP", "'UP'"), ("on", "True"), ("active", "'active'"), ("", "None")],
        ids=["upper case", "yaml on", "active", "empty"])
    def test_what_is_no_link_state(self, project, captured_logs, made,
                                   written, read):
        conf = project(adapters="          - link_state: " + written + "\n"
                                "            network_source: mgmt")

        assert _run_cli(["--conf", str(conf), "provision"]) == 2

        assert _errors(captured_logs) == [
            "invalid network adapter configuration: "
            f"c1.vms.vm01.network_adapters[0] has link_state {read}; it must "
            "be 'up' or 'down'"]
        assert made() == []

    def test_both_problems_of_one_adapter_are_named(self, project,
                                                     captured_logs, made):
        conf = project(adapters="          - link_state: upp")

        assert _run_cli(["--conf", str(conf), "provision"]) == 2

        assert _errors(captured_logs) == [
            "invalid network adapter configuration: "
            "c1.vms.vm01.network_adapters[0] has link_state 'upp'; it must "
            "be 'up' or 'down'; c1.vms.vm01.network_adapters[0] has no "
            "network_source, the network it attaches to"]
        assert made() == []

    @pytest.mark.parametrize("link_state,state", [
        ("", "up"), ("            link_state: down\n", "down")],
        ids=["left out", "down"])
    def test_one_without_link_state_is_up(self, project, fake_shell, tmp_path,
                                          link_state, state):
        """The interface boxman attaches: its link is up unless the adapter
        says otherwise. (The fake host brings no VM up, so ``provision``
        still ends in exit 2, after the configuration.)"""
        attached = tmp_path / "attached.xml"
        fake_shell.on("virsh", "attach-device", does=lambda call: (
            attached.write_text(Path(call.argv[-2]).read_text())))
        conf = project(adapters=("          - name: adapter_1\n"
                                 + link_state
                                 + "            network_source: mgmt"))

        _run_cli(["--conf", str(conf), "provision"])

        xml = attached.read_text()
        assert f"<source network='{NETWORK}'/>" in xml
        assert f"<link state='{state}'/>" in xml


#: a task for ``run hello``
TASKS = "tasks:\n  hello:\n    command: echo hi\n"


#: what the message adds for a ``workspace.env_file`` boxman writes
NOT_YET = ("; boxman writes it when it provisions the project "
           "(its first 'boxman up')")
#: ``workspace.env_file`` as written, and where the file is: ``project``'s
#: workspace is ``<tmp>/ws``, and the tests run in ``<tmp>``
SPELLINGS = [
    ("relative", "myenv.sh", "{ws}/myenv.sh"),
    ("relative-up", "../shared/myenv.sh", "{tmp}/shared/myenv.sh"),
    ("absolute", "{tmp}/elsewhere/myenv.sh", "{tmp}/elsewhere/myenv.sh"),
    ("home", "~/envs/myenv.sh", "{home}/envs/myenv.sh"),
]


def _spelled(template: str, tmp_path: Path) -> str:
    return template.format(tmp=tmp_path, ws=tmp_path / "ws", home=Path.home())


def _with_env_file(conf: Path, env_file) -> Path:
    """*conf* with ``workspace.env_file: <env_file>``."""
    conf.write_text(conf.read_text().replace(
        "workspace:\n", f"workspace:\n  env_file: {env_file}\n", 1))
    return conf


class TestAWorkspaceEnvFile:

    @pytest.mark.parametrize("argv", [
        ["ssh", "vm01"], ["run", "hello"], ["run", "--cmd", "true"]],
        ids=" ".join)
    def test_that_is_not_there(self, project, fake_shell, captured_logs,
                               tmp_path, argv):
        missing = tmp_path / "nowhere" / "env.sh"
        conf = _with_env_file(project(extra=TASKS), missing)

        assert _run_cli(["--conf", str(conf), *argv]) == 2

        assert _errors(captured_logs) == [
            f"workspace.env_file: env file not found: {missing}{NOT_YET}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("argv", [["ssh"], ["run", "--cmd", "true"]],
                             ids=" ".join)
    @pytest.mark.parametrize("written, where", [s[1:] for s in SPELLINGS],
                             ids=[s[0] for s in SPELLINGS])
    def test_read_where_boxman_writes_it(self, project, fake_shell, tmp_path,
                                         written, where, argv):
        """``ssh`` and ``run``, started in another directory than
        ``workspace.path``, source the file where ``up`` writes boxman's
        generated env.sh: a relative path is under ``workspace.path``."""
        where = Path(_spelled(where, tmp_path))
        conf = _with_env_file(project(), _spelled(written, tmp_path))
        files = BoxmanManager(config=str(conf)).config["workspace"]["files"]
        assert str(where) in files
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text("export GATEWAYHOST=c1_vm01\n")
        fake_shell.on("source", stdout="GATEWAYHOST=c1_vm01\0")

        assert _run_cli(["--conf", str(conf), *argv]) == 0

        assert fake_shell.ran("source").argv[-1] == str(where)
        # run --cmd hands the command to ansible, on every host
        command = fake_shell.ran("ssh" if argv == ["ssh"] else "ansible")
        assert command.kwargs["env"]["GATEWAYHOST"] == "c1_vm01"

    def test_under_a_relative_workspace_path(self, project, fake_shell,
                                             tmp_path):
        """A relative ``workspace.path`` is under the directory boxman runs
        in, for the file written and the file read alike."""
        where = tmp_path / "ws" / "myenv.sh"
        conf = project()
        conf.write_text(conf.read_text().replace(
            f"  path: {tmp_path / 'ws'}\n", "  path: ws\n", 1))
        _with_env_file(conf, "myenv.sh")
        files = BoxmanManager(config=str(conf)).config["workspace"]["files"]
        assert str(where) in files
        where.parent.mkdir(parents=True)
        where.write_text("export GATEWAYHOST=c1_vm01\n")
        fake_shell.on("source", stdout="GATEWAYHOST=c1_vm01\0")

        assert _run_cli(["--conf", str(conf), "ssh"]) == 0

        assert fake_shell.ran("source").argv[-1] == str(where)
        assert fake_shell.ran("ssh").argv[-1] == "c1_vm01"

    @pytest.mark.parametrize("argv", [["ssh", "vm01"], ["run", "--cmd", "true"]],
                             ids=" ".join)
    @pytest.mark.parametrize("written, where", [s[1:] for s in SPELLINGS],
                             ids=[s[0] for s in SPELLINGS])
    def test_that_boxman_has_not_written_yet(self, project, fake_shell,
                                             captured_logs, tmp_path,
                                             written, where, argv):
        """Before the first ``up`` the file boxman writes is not there: the
        message names it where it will be, and says when it is written."""
        conf = _with_env_file(project(), _spelled(written, tmp_path))

        assert _run_cli(["--conf", str(conf), *argv]) == 2

        assert _errors(captured_logs) == [
            f"workspace.env_file: env file not found: "
            f"{_spelled(where, tmp_path)}{NOT_YET}"]
        assert fake_shell.calls == []

    def test_that_boxman_does_not_write(self, project, fake_shell,
                                        captured_logs, tmp_path):
        """Without ``workspace.path`` boxman writes no workspace file: a
        relative ``env_file`` is under the directory boxman runs in, and the
        message does not send anyone to ``up`` for it."""
        conf = project()
        conf.write_text(conf.read_text().replace(
            f"  path: {tmp_path / 'ws'}\n", "", 1))
        _with_env_file(conf, "myenv.sh")

        assert _run_cli(["--conf", str(conf), "ssh", "vm01"]) == 2

        assert _errors(captured_logs) == [
            f"workspace.env_file: env file not found: {tmp_path / 'myenv.sh'}"]
        assert fake_shell.calls == []

    def test_that_bash_cannot_source(self, project, fake_shell, captured_logs,
                                     tmp_path):
        env_file = tmp_path / "env.sh"
        env_file.write_text("export A=(\n")
        fake_shell.on("source", stderr="env.sh: line 1: syntax error\n",
                      code=2)
        conf = _with_env_file(project(), env_file)

        assert _run_cli(["--conf", str(conf), "ssh", "vm01"]) == 2

        assert _errors(captured_logs) == [
            f"workspace.env_file: failed to source env file {env_file}: "
            f"env.sh: line 1: syntax error"]
        assert not fake_shell.runs("ssh")


    def test_the_workspace_env_sh_that_bash_cannot_source(
            self, project, fake_shell, captured_logs, tmp_path):
        """Without ``env_file``, the ``env.sh`` the workspace's ``files:``
        declare is sourced, once it is there."""
        env_sh = tmp_path / "ws" / "env.sh"
        env_sh.parent.mkdir(parents=True)
        env_sh.write_text("export A=(\n")
        fake_shell.on("source", stderr="env.sh: line 1: syntax error\n",
                      code=2)
        conf = project()
        conf.write_text(conf.read_text().replace(
            "workspace:\n", "workspace:\n  files:\n    env.sh: ''\n", 1))

        assert _run_cli(["--conf", str(conf), "ssh", "vm01"]) == 2

        assert _errors(captured_logs) == [
            f"workspace.files.env.sh: failed to source env file {env_sh}: "
            f"env.sh: line 1: syntax error"]
        assert not fake_shell.runs("ssh")


#: a lab whose block names no lab
NAMELESS = LAB.format(enabled="true").replace("  lab_name: lab1\n", "")
#: a lab whose sw1 has a startup-config template that is not there
TEMPLATED = LAB.format(enabled="true").replace(
    "        image: alpine\n",
    "        image: alpine\n        startup-config: configs/sw1.cfg.j2\n")


@pytest.fixture
def containerlab(monkeypatch):
    """containerlab and docker are on PATH: the commands are the fake
    shell's to answer."""
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: (
        f"/usr/bin/{name}" if name in ("containerlab", "docker")
        else which(name, *args, **kwargs)))


class TestAContainerlabBlock:

    @pytest.mark.parametrize("verb", [
        *(["netlab", *verb] for verb in TestNetlab.VERBS), ["up"],
        ["provision"]], ids=" ".join)
    def test_without_lab_name(self, project, fake_shell, captured_logs,
                              containerlab, verb):
        conf = project(extra=NAMELESS)

        assert _run_cli(["--conf", str(conf), *verb]) == 2

        assert _errors(captured_logs) == ["containerlab.lab_name is required"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("verb", [["netlab", "deploy"], ["up"],
                                      ["provision"]], ids=" ".join)
    def test_with_a_template_that_is_not_there(
            self, project, fake_shell, captured_logs, containerlab,
            tmp_path, verb):
        conf = project(extra=TEMPLATED)

        assert _run_cli(["--conf", str(conf), *verb]) == 2

        assert _errors(captured_logs) == [
            f"containerlab.topology.nodes.sw1.startup-config: template not "
            f"found: {tmp_path / 'configs' / 'sw1.cfg.j2'}"]
        assert fake_shell.calls == []

    def test_deprovision_skips_a_lab_without_lab_name(
            self, project, fake_shell, captured_logs, containerlab):
        """As it skips the lab when containerlab is gone: the VMs are
        still torn down."""
        conf = project(extra=NAMELESS)

        _run_cli(["--conf", str(conf), "deprovision"])

        assert ("skipping containerlab destroy: containerlab.lab_name is "
                "required") in [r.getMessage() for r in captured_logs.records]
        assert not fake_shell.runs("containerlab")
        # and it went on to the VMs
        assert fake_shell.runs("virsh")


class TestAContainerlabCommand:

    @pytest.mark.parametrize("verb", ["inspect", "destroy"])
    def test_that_fails(self, project, fake_shell, captured_logs, capsys,
                        containerlab, verb):
        fake_shell.on("containerlab", verb, code=1,
                      stderr="INFO reading lab\nError: permission denied\n")
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", verb]) == 2

        assert _errors(captured_logs) == [
            f"containerlab {verb} failed for lab 'lab1' "
            f"(Error: permission denied)"]
        assert capsys.readouterr().out == ""
        assert len(fake_shell.runs("containerlab")) == 1

    @pytest.mark.parametrize("said", [
        {"stderr": "Error: no containers found\n"},
        {"stdout": "INFO No containers found\n"}], ids=["stderr", "stdout"])
    def test_destroy_of_a_lab_that_is_gone(self, project, fake_shell,
                                           captured_logs, containerlab, said):
        """Nothing to destroy is not a failure to destroy it."""
        fake_shell.on("containerlab", "destroy", code=1, **said)
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", "destroy"]) == 0

        assert _errors(captured_logs) == []
        assert ("containerlab lab 'lab1' was not running: nothing to "
                "destroy") in [r.getMessage() for r in captured_logs.records]

    def test_inspect_that_works_prints_the_lab(self, project, fake_shell,
                                               capsys, containerlab):
        fake_shell.on("containerlab", "inspect",
                      stdout='{"containers": []}\n')
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", "inspect"]) == 0

        assert capsys.readouterr().out == '{\n  "containers": []\n}\n'

    def test_destroy_that_works(self, project, fake_shell, captured_logs,
                                containerlab):
        conf = project(extra=LAB.format(enabled="true"))

        assert _run_cli(["--conf", str(conf), "netlab", "destroy"]) == 0

        assert _errors(captured_logs) == []
        assert fake_shell.ran("containerlab").argv[:3] == [
            "containerlab", "destroy", "--name"]


class TestVmsNamingNoVm:

    @pytest.mark.parametrize("verb", [
        ["snapshot", "log", "--json"], ["snapshot", "take"],
        ["storage", "df"], ["control", "start"]], ids=" ".join)
    def test_is_refused(self, project, fake_shell, captured_logs, capsys,
                        verb):
        conf = project()

        assert _run_cli(["--conf", str(conf), *verb,
                         "--vms", "vm01,nope"]) == 2

        assert _errors(captured_logs) == [
            "--vms: this project has no VM named 'nope'"]
        assert capsys.readouterr().out == ""
        assert fake_shell.calls == []

    @pytest.mark.parametrize("vms", ["vm01", "c1_vm01"])
    def test_a_name_the_project_has(self, project, printed, vms):  # noqa: F811
        conf = project()

        assert _run_cli(["--conf", str(conf), "snapshot", "log", "--json",
                         "--vms", vms]) == 0

        assert printed.readouterr().out == "[]\n"

    def test_a_cluster_the_project_has_not(self, project, fake_shell,
                                           captured_logs):
        conf = project()

        assert _run_cli(["--conf", str(conf), "control", "start",
                         "--cluster", "nope"]) == 2

        assert _errors(captured_logs) == [
            "cluster 'nope' not found in config (available: c1)"]
        assert fake_shell.calls == []

    def test_finish_install_says_it_in_its_own_words(
            self, project, fake_shell, captured_logs):
        conf = project()

        assert _run_cli(["--conf", str(conf), "control", "finish-install",
                         "--vms", "nope"]) == 2

        assert _errors(captured_logs) == [
            "control finish-install: there is no VM 'nope' -- nothing was "
            "ejected"]
        assert fake_shell.calls == []


def test_run_without_tasks(project, fake_shell, captured_logs):
    conf = project()

    assert _run_cli(["--conf", str(conf), "run", "hello"]) == 2

    assert _errors(captured_logs) == [
        "no 'tasks' section found in conf.yml. Define tasks or use --cmd "
        "for ad-hoc commands."]
    assert fake_shell.calls == []


# ---------------------------------------------------------------------------
# A config file that cannot be read
# ---------------------------------------------------------------------------

#: the ways a config file named on the command line cannot be read
CANNOT_BE_READ = ["missing", "directory", "mode-000", "binary"]
#: what is said of each, for the project config or the app config (kind)
SAID = {
    "missing": "{kind} config not found: {path}",
    "directory": "{kind} config {path} is not a file",
    "mode-000": "{kind} config {path} cannot be read: Permission denied",
    # then the codec's own words
    "binary": "{kind} config {path} cannot be read: ",
}
#: verbs that read boxman.yml
READ_THE_APP_CONFIG = [
    ["conf"], ["ps"], ["up"], ["destroy", "-y"], ["create-templates"],
    ["storage", "pools"],
    ["import-image", "--uri", "file:///nowhere/manifest.json", "--provider",
     "libvirt"]]
#: verbs that read the project config
READ_THE_PROJECT_CONFIG = [
    ["conf"], ["ps"], ["up"], ["destroy", "-y"], ["create-templates"],
    ["ssh", "vm01"], ["run", "--cmd", "true"]]


def _cannot_be_read(path: Path, how: str) -> None:
    """Leave at *path* a config file that cannot be read *how*: nothing
    there, a directory, a file this user may not read (skipped where mode
    000 does not stop this user, as root) or one that is not text."""
    if how == "directory":
        path.mkdir()
    elif how == "mode-000":
        path.write_text("runtime: local\n")
        path.chmod(0)
        if os.access(path, os.R_OK):
            path.chmod(0o600)
            pytest.skip("mode 000 does not stop this user reading a file")
    elif how == "binary":
        path.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x00")


def _is_said(error: str, kind: str, path, how: str) -> bool:
    said = SAID[how].format(kind=kind, path=path)
    if how == "binary":
        return error.startswith(said) and "can't decode byte 0x89" in error
    return error == said


def _default_app_config() -> Path:
    return Path(os.environ["HOME"]) / ".config" / "boxman" / "boxman.yml"


class TestAConfigFileThatCannotBeRead:

    @pytest.mark.parametrize("verb", READ_THE_APP_CONFIG, ids=" ".join)
    @pytest.mark.parametrize("how", CANNOT_BE_READ)
    def test_the_app_config_named_is_refused_naming_it(
            self, project, tmp_path, fake_shell, captured_logs, how, verb):
        conf = project()
        app = tmp_path / "boxman.yml"
        _cannot_be_read(app, how)

        assert _run_cli(["--conf", str(conf), "--boxman-conf", str(app),
                         *verb]) == 2

        [error] = _errors(captured_logs)
        assert _is_said(error, "boxman", app, how), error
        assert fake_shell.calls == []
        # no other app config was made in its place, and nothing of the
        # project
        assert not _default_app_config().exists()
        assert not (tmp_path / "ws").exists()

    @pytest.mark.parametrize("verb", READ_THE_PROJECT_CONFIG, ids=" ".join)
    @pytest.mark.parametrize("how", CANNOT_BE_READ)
    def test_the_project_config_named_is_refused_naming_it(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, how, verb):
        monkeypatch.chdir(tmp_path)
        conf = tmp_path / "conf.yml"
        _cannot_be_read(conf, how)

        assert _run_cli(["--conf", str(conf), *verb]) == 2

        [error] = _errors(captured_logs)
        assert _is_said(error, "project", conf, how), error
        assert fake_shell.calls == []
        # before boxman.yml is looked for
        assert not _default_app_config().exists()

    @pytest.mark.parametrize("verb", [["conf"], ["up"], ["storage", "pools"]],
                             ids=" ".join)
    def test_a_directory_where_the_app_config_belongs_is_refused(
            self, project, fake_shell, captured_logs, verb):
        """It was taken for no app config at all, and writing the default
        one over it ended in an ``IsADirectoryError`` traceback."""
        conf = project()
        _default_app_config().mkdir(parents=True)

        assert _run_cli(["--conf", str(conf), *verb]) == 2

        assert _errors(captured_logs) == [
            f"boxman config {_default_app_config()} is not a file"]
        assert fake_shell.calls == []

    def test_a_verb_that_does_not_read_the_app_config_is_not_refused(
            self, project, tmp_path, fake_shell, captured_logs):
        conf = project()

        assert _run_cli(["--conf", str(conf), "--boxman-conf",
                         str(tmp_path / "nowhere.yml"),
                         "run", "--cmd", "true"]) == 0

        assert _errors(captured_logs) == []


# ---------------------------------------------------------------------------
# A step of the setup that cannot be taken
# ---------------------------------------------------------------------------

def _main_ends(argv: list[str]) -> tuple[object, BaseException | None]:
    """Run ``main()`` with *argv*: its exit status, and the exception the
    ``SystemExit`` was raised while handling. ``main()`` says a
    ``BoxmanError`` and exits from its ``except``, so that is the error; a
    ``sys.exit()`` met anywhere else has none, or the exception it was
    handling there."""
    from boxman.scripts.app import main

    with patch.object(sys, "argv", ["boxman", *argv]):
        with pytest.raises(SystemExit) as ended:
            main()
    return ended.value.code, ended.value.__context__


class TestARefusalOfTheSetupIsRaised:
    """A step of the setup that cannot be taken raises a ``BoxmanError``,
    which ``main()`` reports in one line, exit 2, as it does any other."""

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose"])
    def test_storage_pools_with_no_project_under_the_docker_runtime(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, runtime):
        """It needs the project whose container libvirt runs in: the
        conf.yml that is not there is the error, as for every verb that
        needs one."""
        monkeypatch.chdir(tmp_path)
        conf = tmp_path / "conf.yml"

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  "storage", "pools"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            f"no project config found ({conf}): under the '{runtime}' "
            f"runtime libvirt runs in a project's container, so run this "
            f"beside that project's conf.yml"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("provider", [[], ["--provider", "libvirt"]],
                             ids=["read-for-its-provider", "with-a-provider"])
    @pytest.mark.parametrize("uri, said", [
        ("file:///nowhere/manifest.json",
         "manifest file not found: /nowhere/manifest.json"),
        ("gopher://host/manifest.json",
         "unsupported manifest URI scheme: 'gopher://host/manifest.json' "
         "(supported: file://, http://, https://)"),
    ], ids=["not-there", "a-scheme-it-cannot-fetch"])
    def test_import_image_of_a_manifest_it_cannot_read(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, uri, said,
            provider):
        """Read to learn its provider, or by the session with --provider:
        the same refusal either way."""
        monkeypatch.chdir(tmp_path)

        code, error = _main_ends(["import-image", "--uri", uri, *provider])

        assert (code, type(error)) == (2, ImageImportError)
        assert type(error.__cause__) is ValueError
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("verb", [["snapshot", "log"], ["snapshot", "list"],
                                      ["up"]], ids=" ".join)
    @pytest.mark.parametrize("kind, said", [
        ("virtualbox",
         "the 'virtualbox' provider only supports the 'local' runtime, but "
         "the resolved runtime is 'docker'. Remove the --runtime flag / the "
         "'runtime:' setting in boxman.yml, or set it to 'local'."),
        ("docker-compose",
         "the docker-compose provider requires runtime 'local' (got "
         "'docker'). The 'docker-compose' runtime is libvirt-in-a-container "
         "— a different setting; see "
         "doc/docker-compose-provider/config-schema.md."),
    ], ids=["virtualbox", "docker-compose"])
    def test_a_provider_that_does_not_run_under_the_runtime(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, under_docker,
            kind, said, verb):
        conf = tmp_path / "conf.yml"
        conf.write_text(
            PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER).replace(
                "  libvirt:\n", "  virtualbox:\n") if kind == "virtualbox"
            else COMPOSE_ONLY.format(ws=tmp_path / "ws"))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  *verb])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("verb", [["snapshot", "log"], ["snapshot", "list"],
                                      ["up"], ["destroy", "-y"]], ids=" ".join)
    def test_a_provider_boxman_does_not_know(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, verb):
        monkeypatch.chdir(tmp_path)
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER)
                        .replace("  libvirt:\n", "  warpdrive:\n"))

        code, error = _main_ends(["--conf", str(conf), *verb])

        assert (code, type(error)) == (2, ConfigError)
        assert type(error.__cause__) is ValueError
        assert _errors(captured_logs) == [
            "unknown provider type: 'warpdrive' (supported: docker-compose, "
            "libvirt, virtualbox)"]
        assert fake_shell.calls == []


@pytest.fixture
def under_docker(tmp_path, monkeypatch):
    """The docker runtime, which is never started: its container is the
    runtime's own business, not these tests'."""
    from boxman.runtime.docker_compose import DockerComposeRuntime

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(DockerComposeRuntime, "ensure_ready", lambda self: None)
    monkeypatch.setattr(BoxmanManager, "prepare_runtime_workdirs",
                        lambda self, workdirs: None)



def _sub_commands_given_sessions() -> list[tuple[str, ...]]:
    """Each sub-command whose handler is given a session for each provider
    (its row of ``VERBS`` needs ``SESSIONS``), as typed, with the arguments
    it requires; import-image with the provider named, so that the provider
    and not the manifest decides."""
    from boxman.scripts.app import VERBS, Needs
    from test_cli_setup_order import _every_sub_command

    typed = []
    for case in _every_sub_command():
        if VERBS[case.handler].needs < Needs.SESSIONS:
            continue
        typed.append(case.argv + (("--provider", "{kind}")
                                  if case.handler == "import_image" else ()))
    return typed


SUB_COMMANDS_GIVEN_SESSIONS = _sub_commands_given_sessions()


def _sub_commands_needing_a_capability() -> list[tuple[tuple[str, ...], str]]:
    """Each sub-command whose row of ``VERBS`` names a capability, as typed
    with the arguments it requires, and the capability."""
    from boxman.scripts.app import VERBS
    from test_cli_setup_order import _every_sub_command

    return [(case.argv, VERBS[case.handler].capability)
            for case in _every_sub_command()
            if VERBS[case.handler].capability is not None]


def _sub_commands_that_take(flag: str) -> list[tuple[str, ...]]:
    """Each sub-command given sessions whose parser takes *flag*, as typed
    with the arguments it requires."""
    from boxman.scripts import cli_parser

    argv, sys.argv = sys.argv, ["boxman"]
    try:
        parser = cli_parser.parse_args()
    finally:
        sys.argv = argv
    return [typed for typed in SUB_COMMANDS_GIVEN_SESSIONS
            if typed[0] != "import-image"
            and not parser.parse_known_args([*typed, flag, "nope"])[1]]


#: each sub-command given sessions that selects VMs, and the flag it selects
#: them by
NAMING = [(typed, flag) for flag in ("--vms", "--cluster")
          for typed in _sub_commands_that_take(flag)]


def _no_such(argv, flag: str) -> str:
    """What *argv* says of ``<flag> nope``."""
    if flag == "--cluster":
        return "cluster 'nope' not found in config (available: c1)"
    if argv[:2] == ("control", "finish-install"):
        # in its own words (TestVmsNamingNoVm)
        return ("control finish-install: there is no VM 'nope' -- nothing "
                "was ejected")
    return "--vms: this project has no VM named 'nope'"


def _vm01(extra: str) -> str:
    """vm01's lines of :data:`PROJECT`, *extra* after its hostname."""
    return "        hostname: vm01\n" + extra


#: name -> what it changes in PROJECT (each old text, its new text), the
#: line provision, up or update says of it, and the verbs that say it
CONFIG_CHECKS = {
    "a-cluster-with-no-workdir": (
        [("workspace:\n  path: {ws}\n", ""), ("    workdir: {ws}/c1\n", "")],
        "clusters.c1 has no workdir: set its workdir, or workspace.path for "
        "one under it", ("provision", "up", "update")),
    "an-adapter-with-no-network": (
        [("            network_source: mgmt\n", "")],
        "invalid network adapter configuration: "
        "c1.vms.vm01.network_adapters[0] ('adapter_1') has no "
        "network_source, the network it attaches to",
        ("provision", "update")),
    "a-clone-identity-policy-there-is-not": (
        [("        hostname: vm01\n", _vm01("        clone_hostname: bogus\n"))],
        "invalid clone identity configuration: c1.vms.vm01.clone_hostname "
        "must be one of auto, off, required, got 'bogus'",
        ("provision", "update")),
    "an-os-there-is-not": (
        [("        hostname: vm01\n", _vm01("        os: plan9\n"))],
        "invalid guest os configuration: c1.vms.vm01.os must be one of "
        "linux, windows, got 'plan9'", ("provision", "update")),
    "a-files-key-out-of-its-root": (
        [("  path: {ws}\n", "  path: {ws}\n  files:\n    ../escape.txt: x\n")],
        "workspace.files: '../escape.txt' is not a path under workspace.path "
        "({ws}): a files: key is relative to it, with no ~, $ or .. out of "
        "it", ("provision", "up", "update")),
    "a-lab-with-no-name": (
        [("clusters:\n", "containerlab:\n  enabled: true\nclusters:\n")],
        "containerlab.lab_name is required", ("provision", "up")),
    "a-hook-naming-no-task": (
        [("clusters:\n", "hooks:\n  post_up: [nope]\nclusters:\n")],
        "hooks.post_up names task 'nope', which is not defined under tasks: "
        "(available: (none))", ("up",)),
    "a-hook-phase-there-is-not": (
        [("clusters:\n", "hooks:\n  post_down: [nope]\nclusters:\n")],
        "hooks: unknown phase(s) post_down; supported: pre_up, post_up",
        ("up",)),
    "a-vm-with-no-base-image": (
        [("    base_image: some-template\n", "")],
        "the following VM(s) have no base_image (set it at the cluster or VM "
        "level): c1.vms.vm01", ("provision", "update")),
    "an-iso-boot-with-no-cdrom": (
        [("        hostname: vm01\n", _vm01("        boot_order: [cdrom, hd]\n"))],
        "the following ISO-boot VM(s) have an invalid 'cdroms:' "
        "configuration: c1.vms.vm01 (boot_order starts with 'cdrom' but no "
        "'cdroms:' are defined)", ("provision", "update")),
    "an-iso-boot-naming-no-iso": (
        [("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n        cdroms: [nope]\n"))],
        "the following ISO-boot VM(s) have an invalid 'cdroms:' "
        "configuration: c1.vms.vm01 (cdroms references unknown iso 'nope' "
        "(declare it under isos:))", ("provision", "update")),
    "a-cdrom-naming-no-iso": (
        [("        hostname: vm01\n", _vm01("        cdroms: [nope]\n"))],
        "invalid cdroms configuration: c1.vms.vm01.cdroms[0] names the iso "
        "'nope', which isos: does not declare (a cdrom names an isos: entry, "
        "or gives its source:)", ("provision", "update")),
    "an-iso-boots-second-cdrom-naming-no-iso": (
        [("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - source: /isos/x.iso\n          - nope\n"))],
        "invalid cdroms configuration: c1.vms.vm01.cdroms[1] names the iso "
        "'nope', which isos: does not declare (a cdrom names an isos: entry, "
        "or gives its source:)", ("provision", "update")),
    "an-install-only-cdrom-naming-no-iso": (
        [("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - source: /isos/x.iso\n"
            "          - name: nope\n            install_only: true\n"))],
        "invalid cdroms configuration: c1.vms.vm01.cdroms[1] names the iso "
        "'nope', which isos: does not declare (a cdrom names an isos: entry, "
        "or gives its source:)", ("provision", "update")),
    "a-cdrom-naming-nothing": (
        [("        hostname: vm01\n", _vm01("        cdroms:\n          - {}\n"))],
        # {{}}: the line is formatted with the workspace
        "invalid cdroms configuration: c1.vms.vm01.cdroms[0] is {{}}, which "
        "names no iso and gives no source (a cdrom names an isos: entry, or "
        "gives its source:)", ("provision", "update")),
}
#: name -> what it changes in PROJECT: a VM's cdroms that name what they
#: are, and whether the docker runtime takes them (an isos: entry it does not)
CDROMS_THAT_NAME_THEIR_MEDIUM = {
    "a-cdrom-from-a-file": ([
        ("        hostname: vm01\n", _vm01(
            "        cdroms:\n          - source: /isos/x.iso\n"))], True),
    # the name is a label: the source wins
    "a-labelled-cdrom-from-a-file": ([
        ("        hostname: vm01\n", _vm01(
            "        cdroms:\n          - name: tools\n"
            "            source: /isos/x.iso\n"))], True),
    "a-cdrom-from-isos": ([
        ("clusters:\n", "isos:\n  inst:\n    uri: https://example.invalid/"
         "x.iso\nclusters:\n"),
        ("        hostname: vm01\n", _vm01("        cdroms: [inst]\n"))], False),
    "an-iso-boots-second-cdrom-from-isos": ([
        ("clusters:\n", "isos:\n  inst:\n    uri: https://example.invalid/"
         "x.iso\nclusters:\n"),
        ("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - source: /isos/x.iso\n"
            "          - inst\n"))], False),
}
#: name -> what it changes in PROJECT: a VM that needs no base_image, or
#: has one, the cluster's left out
NEEDS_NO_BASE_IMAGE = {
    "a-pxe-boot": [
        ("    base_image: some-template\n", ""),
        ("        hostname: vm01\n", _vm01("        boot_order: [network, hd]\n"))],
    "an-iso-boot-from-a-file": [
        ("    base_image: some-template\n", ""),
        ("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - source: /isos/x.iso\n"))],
    # the name is a label: the source wins
    "an-iso-boot-from-a-labelled-file": [
        ("    base_image: some-template\n", ""),
        ("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - name: installer\n"
            "            source: /isos/x.iso\n"))],
    "an-iso-boot-from-isos": [
        ("    base_image: some-template\n", ""),
        ("clusters:\n", "isos:\n  inst:\n    uri: https://example.invalid/"
         "x.iso\nclusters:\n"),
        ("        hostname: vm01\n", _vm01(
            "        boot_order: [cdrom, hd]\n        cdroms: [inst]\n"))],
    "a-vms-own-base-image": [
        ("    base_image: some-template\n", ""),
        ("        hostname: vm01\n", _vm01("        base_image: some-template\n"))],
    "an-oci-base-image": [
        ("    base_image: some-template\n",
         "    base_image: oci://registry.example.invalid/boxman/img:1\n")],
}
#: the same, refused for the docker runtime only
DOCKER_CONFIG_CHECKS = {
    "a-memory-snapshot-dir-the-container-does-not-see": (
        [("    workdir: {ws}/c1\n",
          "    workdir: {ws}/c1\n    memory_snapshot_dir: /snapshots/mem\n")],
        "clusters.c1.memory_snapshot_dir is not supported under the 'docker' "
        "runtime, whose libvirt container does not see that directory; use "
        "the local runtime, or leave it unset so the memory images go to "
        "the cluster workdir", ("provision", "up", "update")),
    "an-iso-boot": (
        [("clusters:\n", "isos:\n  inst:\n    uri: https://example.invalid/"
          "x.iso\nclusters:\n"),
         ("        hostname: vm01\n", _vm01(
             "        boot_order: [cdrom, hd]\n        cdroms: [inst]\n"))],
        "ISO boot ('isos:') is not yet supported under the 'docker' runtime; "
        "use the local runtime (the downloaded ISO is not visible inside the "
        "libvirt container).", ("provision", "update")),
    "an-unattended-install": (
        [("        hostname: vm01\n", _vm01(
            "        os: windows\n        boot_order: [cdrom, hd]\n"
            "        cdroms:\n          - source: /isos/win.iso\n"
            "        unattend: true\n"))],
        "invalid guest os configuration: c1.vms.vm01: an unattended install "
        "needs the local runtime (the answer ISO is built on this host)",
        ("provision", "update")),
}


def _config_check_cases(checks: dict, runtimes) -> list:
    return [pytest.param(runtime, verb, name, id=f"{verb}-{name}-{runtime}")
            for runtime in runtimes for name, (_c, _s, verbs) in checks.items()
            for verb in verbs]


def _with(changes, ws: Path) -> str:
    """:data:`PROJECT` with *changes* made, under the workspace *ws*."""
    text = PROJECT.replace("{adapters}", ADAPTER)
    for old, new in changes:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text.replace("{ws}", str(ws))


#: name -> what it changes in COMPOSE_ONLY, and the line said of it
COMPOSE_CHECKS = {
    "a-box-with-no-image": (
        [("        image: debian:12\n", "        command: sleep 1\n")],
        "box 'c1.web' must define 'image:' or 'build:'."),
    "a-network-the-cluster-has-not": (
        [("        image: debian:12\n",
          "        image: debian:12\n        networks: [nowhere]\n")],
        "box 'c1.web': network 'nowhere' is not defined by this cluster "
        "(available: default). Compose would refuse this file with 'service "
        "\"web\" refers to undefined network nowhere'. Correct the name, "
        "declare the network under 'networks:', or attach it through "
        "'compose_extra:' if it is one boxman does not manage."),
    "a-volume-at-a-relative-path": (
        [("        image: debian:12\n", "        image: debian:12\n"
          "        volumes:\n          - container_path: relative\n")],
        "box 'c1.web': volume container_path 'relative' must be an absolute "
        "path."),
    "a-shared-network-with-no-subnet": (
        [("clusters:\n", "shared_networks:\n  lan:\n    bridge: br0\n"
          "clusters:\n"),
         ("        image: debian:12\n",
          "        image: debian:12\n        networks: [lan]\n")],
        "box 'c1.web': shared network 'lan' needs a 'subnet:' for the docker "
        "macvlan IPAM pool — add it under shared_networks['lan']."),
    "a-readiness-timeout-that-is-no-number": (
        [("    workdir: {ws}/c1\n",
          "    workdir: {ws}/c1\n    readiness_timeout: soon\n")],
        "docker-compose cluster 'c1': readiness_timeout must be an integer "
        "number of seconds (got 'soon')."),
    "two-clusters-of-one-compose-project": (
        [("  c1:\n", "  x_y:\n    provider: docker-compose\n    workdir: "
          "{ws}/x_y\n    boxes:\n      web:\n        image: debian:12\n"
          "  x.y:\n    provider: docker-compose\n    workdir: {ws}/x.y\n"
          "    boxes:\n      web:\n        image: debian:12\n  c1:\n")],
        "clusters 'x_y' and 'x.y' both map to docker compose project "
        "'pairs_x_y' — rename one so their compose state can't collide "
        "(teardown uses --remove-orphans)."),
}


def _compose_with(changes, ws: Path, text: str = COMPOSE_ONLY) -> str:
    for old, new in changes:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text.replace("{ws}", str(ws))


def _registered() -> bool:
    """Whether the project is in the projects cache."""
    from boxman import config_cache

    path = Path(config_cache.DEFAULT_CACHE_DIR).expanduser() / "projects.json"
    return path.exists() and "pairs" in json.loads(path.read_text())


#: the sub-commands given sessions that act on no cluster's VMs by its
#: workdir, or check it themselves (provision, up, update)
_NOT_BY_THEIR_WORKDIRS = ("provision", "up", "update", "import-image",
                          "pxe-boot", "netlab")
#: the others: each acts on the project's VMs, or on those it selects
ACTING_ON_VMS = [argv for argv in SUB_COMMANDS_GIVEN_SESSIONS
                 if argv[0] not in _NOT_BY_THEIR_WORKDIRS]


def _typed(argv) -> str:
    """The words a sub-command was typed in: ``snapshot collapse``."""
    return " ".join(word for word in argv
                    if word[0].isalpha() and word != "value")


@pytest.fixture
def starts(tmp_path, monkeypatch):
    """The docker runtime's start, recorded and never done."""
    from boxman.runtime.docker_compose import DockerComposeRuntime

    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr(DockerComposeRuntime, "ensure_ready",
                        lambda self: started.append(self.container_name))
    return started


def _was_started(tmp_path: Path) -> None:
    """The docker runtime of the project in *tmp_path* has been started: its
    start makes its data directory first, and its libvirt keeps its state
    there."""
    (tmp_path / ".boxman" / "runtime" / "docker" / "data").mkdir(parents=True)


class TestWhatTheConfigRefusesIsRefusedFirst:
    """A refusal that the config alone decides is made before the setup
    acts: the runtime is neither given the workdirs nor started, and no
    command runs."""

    @pytest.mark.parametrize("argv", SUB_COMMANDS_GIVEN_SESSIONS, ids=_typed)
    @pytest.mark.parametrize("kind, said", [
        ("virtualbox",
         "the 'virtualbox' provider only supports the 'local' runtime, but "
         "the resolved runtime is 'docker'. Remove the --runtime flag / the "
         "'runtime:' setting in boxman.yml, or set it to 'local'."),
        ("docker-compose",
         "the docker-compose provider requires runtime 'local' (got "
         "'docker'). The 'docker-compose' runtime is libvirt-in-a-container "
         "— a different setting; see "
         "doc/docker-compose-provider/config-schema.md."),
    ], ids=["virtualbox", "docker-compose"])
    def test_a_provider_the_runtime_does_not_run_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, kind, said,
            argv):
        """Under the docker runtime the libvirt container was started, and
        the project's workdirs made for it, before the provider was
        refused."""
        conf = tmp_path / "conf.yml"
        conf.write_text(
            PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER).replace(
                "  libvirt:\n", "  virtualbox:\n") if kind == "virtualbox"
            else COMPOSE_ONLY.format(ws=tmp_path / "ws"))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  *(word.format(kind=kind) for word in argv)])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert starts == []
        assert not (tmp_path / "ws").exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("app_config", [
        [], ["--boxman-conf", "{tmp}/nowhere/boxman.yml"]],
        ids=["the-default-path", "a-path-with-nothing-there"])
    @pytest.mark.parametrize("runtime", ["docker", "docker-compose"])
    def test_storage_pools_with_no_project_reads_no_boxman_yml(
            self, tmp_path, fake_shell, captured_logs, starts, runtime,
            app_config):
        """Only the command line names its runtime: boxman.yml was read
        first, and made at its default path when nothing was there; one
        named that is not there was said instead."""
        conf = tmp_path / "conf.yml"

        code, error = _main_ends([
            "--conf", str(conf), "--runtime", runtime,
            *(word.format(tmp=tmp_path) for word in app_config),
            "storage", "pools"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            f"no project config found ({conf}): under the '{runtime}' "
            f"runtime libvirt runs in a project's container, so run this "
            f"beside that project's conf.yml"]
        assert fake_shell.calls == []
        assert not (Path(os.environ["HOME"]) / ".config" / "boxman"
                    / "boxman.yml").exists()

    @pytest.mark.parametrize("argv", [
        argv for argv in SUB_COMMANDS_GIVEN_SESSIONS if argv[0] != "import-image"],
        ids=_typed)
    def test_a_provider_boxman_does_not_know_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, argv):
        """Its session was built, and the registry's refusal met, once the
        runtime had been given the workdirs and started."""
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER)
                        .replace("  libvirt:\n", "  warpdrive:\n"))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  *argv])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "unknown provider type: 'warpdrive' (supported: docker-compose, "
            "libvirt, virtualbox)"]
        assert fake_shell.calls == []
        assert starts == []
        assert not (tmp_path / "ws").exists()

    @pytest.mark.parametrize("argv", SUB_COMMANDS_GIVEN_SESSIONS, ids=_typed)
    def test_a_session_that_refuses_its_config_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, argv):
        """libvirt's session refuses a guest_clock_wait no command could
        use, before any command runs: it did so once the runtime had been
        given the workdirs and started."""
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER))
        app_config = tmp_path / "boxman.yml"
        app_config.write_text(
            "providers:\n  libvirt:\n    guest_clock_wait: -5\n")

        code, error = _main_ends([
            "--conf", str(conf), "--boxman-conf", str(app_config),
            "--runtime", "docker",
            *(word.format(kind="libvirt") for word in argv)])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "guest_clock_wait in provider.libvirt (conf.yml) or "
            "providers.libvirt (boxman.yml) must be a number of seconds, 0 or "
            "more (0 asks the guest agent once, without waiting), not -5"]
        assert fake_shell.calls == []
        assert starts == []
        assert not (tmp_path / "ws").exists()

    @pytest.mark.parametrize("argv, needed", _sub_commands_needing_a_capability(),
                             ids=lambda value: value if isinstance(value, str)
                             else _typed(value))
    def test_a_capability_no_selected_cluster_has_starts_nothing(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            argv, needed):
        """No provider registered today both runs under the docker runtime
        and lacks a capability: libvirt, the one that runs there, has them
        all. Here it lacks the one the sub-command needs. The refusal is
        the specs' and the arguments' to make, and was made once the
        runtime had been given the workdirs and started."""
        import dataclasses

        from boxman.providers import PROVIDERS

        spec = PROVIDERS["libvirt"]
        monkeypatch.setitem(PROVIDERS, "libvirt", dataclasses.replace(
            spec, capabilities=spec.capabilities - {needed}))
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  *argv])

        assert (code, type(error)) == (2, CapabilityError)
        assert _errors(captured_logs) == [
            f"'{_typed(argv)}' needs {needed}, which no selected cluster has "
            f"(c1: libvirt)"]
        assert fake_shell.calls == []
        assert starts == []
        assert not (tmp_path / "ws").exists()

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("argv, flag", NAMING,
                             ids=[f"{_typed(argv)} {flag}" for argv, flag in NAMING])
    def test_a_vm_or_cluster_the_project_has_not_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, argv,
            flag):
        """The handler refused it: under the docker runtime once the
        container had been started, and the workdirs made for it. Under the
        local runtime it is refused as before."""
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=tmp_path / "ws", adapters=ADAPTER))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  *argv, flag, "nope"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [_no_such(argv, flag)]
        assert fake_shell.calls == []
        assert starts == []
        assert not (tmp_path / "ws").exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("runtime, argv, extra, refused, said", [
        *((runtime, ["snapshot", "delete"], "", SnapshotError,
           "snapshot name is required for delete")
          for runtime in ("docker", "local")),
        *((runtime, ["control", "finish-install"], "", ConfigError,
           "control finish-install: no selected VM has install-only media -- "
           "nothing was ejected")
          for runtime in ("docker", "local")),
        # under the local runtime this directory is one it can use
        ("docker", ["snapshot", "take", "--name", "s1"],
         "    memory_snapshot_dir: /snapshots/mem\n", ConfigError,
         "clusters.c1.memory_snapshot_dir is not supported under the 'docker' "
         "runtime, whose libvirt container does not see that directory; use "
         "the local runtime, or leave it unset so the memory images go to "
         "the cluster workdir"),
    ], ids=["snapshot-delete-with-no-name-docker",
            "snapshot-delete-with-no-name-local",
            "finish-install-of-no-install-docker",
            "finish-install-of-no-install-local",
            "snapshot-take-into-a-directory-it-cannot-use-docker"])
    def test_a_handlers_own_refusal_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, argv,
            extra, refused, said):
        """The handler refused these from the config and its arguments, as
        it does: under the docker runtime once the container had been
        started, and the workdirs made for it."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=ws, adapters=ADAPTER).replace(
            f"    workdir: {ws}/c1\n", f"    workdir: {ws}/c1\n{extra}"))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  *argv])

        assert (code, type(error)) == (2, refused)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize(
        "runtime, verb, check",
        _config_check_cases(CONFIG_CHECKS, ("docker", "local"))
        + _config_check_cases(DOCKER_CONFIG_CHECKS, ("docker",)))
    def test_a_check_of_provision_up_or_update_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, verb,
            check):
        """provision, up and update check the config before they make
        anything: under the docker runtime that was once the container had
        been started and the workdirs made for it. Under the local runtime
        each is refused as before, with no command run."""
        changes, said, _verbs = {**CONFIG_CHECKS, **DOCKER_CONFIG_CHECKS}[check]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  verb, *(["-y"] if verb == "update" else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said.format(ws=ws)]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("runtime, check", [
        (runtime, check) for runtime in ("docker", "local")
        for check, (_c, _s, verbs) in CONFIG_CHECKS.items()
        if "up" in verbs and "hook" not in check])
    def test_an_up_it_refuses_runs_no_hook(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, check):
        """A ``pre_up`` hook runs before the project is touched, and what
        the config alone refuses is refused before it: a hook that claims
        something, or takes a while, is not run for an ``up`` that cannot
        go on. A hook would be a command, and none is run."""
        changes, said, _verbs = CONFIG_CHECKS[check]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws) + (
            "tasks:\n  claim:\n    command: touch claimed\n"
            "hooks:\n  pre_up: [claim]\n"))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  "up"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said.format(ws=ws)]
        assert fake_shell.calls == []
        assert starts == []

    @pytest.mark.parametrize("check", sorted({**CONFIG_CHECKS,
                                              **DOCKER_CONFIG_CHECKS}))
    def test_a_first_up_under_the_docker_runtime_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, check):
        """A first up provisions, so it makes provision's checks too: it
        made those that up on a project that is there does not once the
        container had been started, the workdirs made for it, and its
        libvirt had said that no VM was there. A runtime never started has
        none: that is told before the start, and nothing is run."""
        changes, said, _verbs = {**CONFIG_CHECKS, **DOCKER_CONFIG_CHECKS}[check]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  "up"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said.format(ws=ws)]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("started", [False, True],
                             ids=["never-started", "started-before"])
    def test_an_up_with_no_vm_to_bring_up_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, started):
        """The config has none: up said it once the runtime was started."""
        if started:
            _was_started(tmp_path)
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        text = _with([], ws)
        conf.write_text(text[:text.index("    vms:\n")])

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  "up"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == ["no VMs defined in configuration"]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()

    def test_a_first_up_makes_provisions_checks_once(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts):
        """What one of them warns of is said once, not again when the up
        comes to provision."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([("      vm01:\n        hostname: vm01\n",
                                "      vm_01:\n")], tmp_path / "ws"))

        _run_cli(["--conf", str(conf), "--runtime", "docker", "up"])

        assert starts == ["boxman-libvirt-pairs"]
        assert _registered()
        assert len([record for record in captured_logs.records
                    if "has no hostname:" in record.getMessage()]) == 1

    def test_an_up_of_a_runtime_that_was_started_asks_it_first(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts):
        """Its libvirt may have the VMs, and only it can tell: up on a
        project that is there does not ask for what a clone needs, so
        provision's checks wait for the listing, as under the local
        runtime."""
        _was_started(tmp_path)
        domain = "bprj__pairs__bprj_c1_vm01"
        fake_shell.on(when=lambda call: True)
        fake_shell.on("virsh", "list", "--all", "--name", stdout=f"{domain}\n")
        fake_shell.on("virsh", "list", "--all",
                      stdout=f" Id   Name   State\n----\n 1    {domain}   running\n")
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        monkeypatch.delenv("GATEWAYHOST", raising=False)
        changes, _said, _verbs = CONFIG_CHECKS["a-vm-with-no-base-image"]
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", "docker", "up"]) == 0

        assert _errors(captured_logs) == []
        assert starts == ["boxman-libvirt-pairs"]

    @pytest.mark.parametrize("there, dry_run", [
        (False, True), (True, False), (True, True)],
        ids=["a-vm-to-add-dry-run", "a-vm-that-is-there",
             "a-vm-that-is-there-dry-run"])
    def test_an_iso_boot_update_is_refused_under_the_docker_runtime_first(
            self, tmp_path, fake_shell, captured_logs, starts, there,
            dry_run):
        """update met it as it cloned the VM, once the networks were
        reconciled; for a VM already there, as that VM's failure once the
        others were updated; and a dry run said it would clone the VM, and
        exited 0. Every command is answered: none is run."""
        fake_shell.on(when=lambda call: True)
        if there:
            fake_shell.on("virsh", "list", stdout="bprj__pairs__bprj_c1_vm01\n")
        changes, said, _verbs = DOCKER_CONFIG_CHECKS["an-iso-boot"]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  "update", "-y",
                                  *(["--dry-run"] if dry_run else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    def test_an_iso_boot_update_under_the_local_runtime_goes_on(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts):
        """The local runtime sees this host's ISOs: update is not refused
        for one, and a dry run goes on to list what is there, as before."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(DOCKER_CONFIG_CHECKS["an-iso-boot"][0],
                              tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", "local",
                         "update", "-y", "--dry-run"]) == 0
        assert _errors(captured_logs) == []
        assert fake_shell.runs("virsh", "list")

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("there, dry_run", [
        (False, True), (True, False), (True, True)],
        ids=["a-vm-to-add-dry-run", "a-vm-that-is-there",
             "a-vm-that-is-there-dry-run"])
    def test_a_vm_with_no_base_image_is_refused_by_update_first(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, there,
            dry_run):
        """update met it only for a VM it added, once the networks were
        reconciled: a dry run said it would clone the VM, and exited 0, and
        a VM already there was updated. Every command is answered: none is
        run."""
        fake_shell.on(when=lambda call: True)
        if there:
            fake_shell.on("virsh", "list", stdout="bprj__pairs__bprj_c1_vm01\n")
        changes, said, _verbs = CONFIG_CHECKS["a-vm-with-no-base-image"]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  "update", "-y",
                                  *(["--dry-run"] if dry_run else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    def test_a_vm_with_no_base_image_registers_nothing(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime):
        """provision registered the project before it found that a VM had
        nothing to clone from, so the provision of the corrected config was
        refused, for a project already registered, until it was given
        --force."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        changes, said, _verbs = CONFIG_CHECKS["a-vm-with-no-base-image"]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))
        argv = ["--conf", str(conf), "--runtime", runtime, "provision"]

        code, error = _main_ends(argv)

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert not _registered()
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()

        captured_logs.clear()
        conf.write_text(_with([], ws))
        _run_cli(argv)

        assert not [line for line in _errors(captured_logs)
                    if "already registered" in line or "base_image" in line]
        assert _registered()

    @pytest.mark.parametrize("runtime, kind", [
        (runtime, kind) for runtime in ("docker", "local")
        for kind in NEEDS_NO_BASE_IMAGE
        # under docker an isos: entry is refused for the runtime
        if (runtime, kind) != ("docker", "an-iso-boot-from-isos")])
    def test_a_vm_that_needs_no_base_image_is_not_refused(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime, kind):
        """A VM that boots from an ISO or the network is made by
        virt-install, from nothing: it needs no base_image. One that has its
        own, or an oci:// one, has one. update's dry run goes on to list
        what is there."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(NEEDS_NO_BASE_IMAGE[kind], tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", runtime,
                         "update", "-y", "--dry-run"]) == 0
        assert _errors(captured_logs) == []
        assert fake_shell.runs("virsh", "list")

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("kind", [
        "a-pxe-boot", "an-iso-boot-from-a-file",
        "an-iso-boot-from-a-labelled-file", "a-vms-own-base-image"])
    def test_a_vm_that_needs_no_base_image_is_provisioned(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime, kind):
        """provision goes past its checks and registers the project. Every
        command is answered; what a VM's start makes of that is not the
        point here."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        # the boot ISO virt-install is given is there
        iso = tmp_path / "x.iso"
        iso.write_bytes(b"iso")
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(NEEDS_NO_BASE_IMAGE[kind], tmp_path / "ws")
                        .replace("/isos/x.iso", str(iso)))

        _run_cli(["--conf", str(conf), "--runtime", runtime, "provision"])

        assert not [line for line in _errors(captured_logs)
                    if "base_image" in line or "cdroms" in line]
        assert _registered()

    def test_a_vm_with_no_base_image_on_a_project_that_is_there_is_up(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts):
        """up on a project whose VMs are all there clones nothing, so it
        does not ask for a base_image: only a first up, which provisions,
        does, with provision's other checks (once the listing has said
        nothing is there, unless the runtime was never started)."""
        domain = "bprj__pairs__bprj_c1_vm01"
        fake_shell.on(when=lambda call: True)
        fake_shell.on("virsh", "list", "--all", "--name", stdout=f"{domain}\n")
        fake_shell.on("virsh", "list", "--all",
                      stdout=f" Id   Name   State\n----\n 1    {domain}   running\n")
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        monkeypatch.delenv("GATEWAYHOST", raising=False)
        changes, _said, _verbs = CONFIG_CHECKS["a-vm-with-no-base-image"]
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", "local", "up"]) == 0
        assert _errors(captured_logs) == []

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("check", [
        "a-cdrom-naming-no-iso", "an-iso-boots-second-cdrom-naming-no-iso"])
    @pytest.mark.parametrize("there, dry_run", [
        (False, True), (True, False), (True, True)],
        ids=["a-vm-to-add-dry-run", "a-vm-that-is-there",
             "a-vm-that-is-there-dry-run"])
    def test_a_cdrom_naming_no_iso_is_refused_by_update_first(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, check,
            there, dry_run):
        """update met it as it cloned a VM to add, once the networks were
        reconciled, and a dry run said it would clone the VM, and exited 0;
        a VM already there failed on its own, once the others were updated.
        Every command is answered: none is run."""
        fake_shell.on(when=lambda call: True)
        if there:
            fake_shell.on("virsh", "list", stdout="bprj__pairs__bprj_c1_vm01\n")
        changes, said, _verbs = CONFIG_CHECKS[check]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  "update", "-y",
                                  *(["--dry-run"] if dry_run else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    def test_a_cdrom_naming_no_iso_registers_nothing(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime):
        """provision registered the project, and defined its networks,
        before it found the cdrom, so the provision of the corrected config
        was refused, for a project already registered, until it was given
        --force."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        changes, said, _verbs = CONFIG_CHECKS["a-cdrom-naming-no-iso"]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, ws))
        argv = ["--conf", str(conf), "--runtime", runtime, "provision"]

        code, error = _main_ends(argv)

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert not _registered()
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()

        captured_logs.clear()
        conf.write_text(_with([], ws))
        _run_cli(argv)

        assert not [line for line in _errors(captured_logs)
                    if "already registered" in line or "cdrom" in line]
        assert _registered()

    def test_every_cdrom_naming_no_iso_is_said_in_one_line(
            self, tmp_path, fake_shell, captured_logs, starts):
        """Each entry is named, with its VM and its place in the list."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([("        hostname: vm01\n", _vm01(
            "        cdroms:\n          - nope\n"
            "          - source: /isos/x.iso\n          - name: nope2\n"))], ws))

        code, error = _main_ends(["--conf", str(conf), "provision"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "invalid cdroms configuration: c1.vms.vm01.cdroms[0] names the iso "
            "'nope', which isos: does not declare; c1.vms.vm01.cdroms[2] names "
            "the iso 'nope2', which isos: does not declare (a cdrom names an "
            "isos: entry, or gives its source:)"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("runtime, kind", [
        (runtime, kind) for runtime in ("docker", "local")
        for kind, (_changes, under_docker) in CDROMS_THAT_NAME_THEIR_MEDIUM.items()
        # under docker an isos: entry is refused for the runtime
        if runtime == "local" or under_docker])
    def test_a_cdrom_that_names_its_medium_is_not_refused(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime, kind):
        """A source is the medium, a name beside it a label; a name isos:
        declares is looked up there. update's dry run goes on to list what
        is there."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(CDROMS_THAT_NAME_THEIR_MEDIUM[kind][0],
                              tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", runtime,
                         "update", "-y", "--dry-run"]) == 0
        assert _errors(captured_logs) == []
        assert fake_shell.runs("virsh", "list")

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("kind", [
        "a-cdrom-from-a-file", "a-labelled-cdrom-from-a-file"])
    def test_a_cdrom_from_a_file_is_provisioned(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts,
            runtime, kind):
        """provision goes past its checks and registers the project. Every
        command is answered; what a VM's start makes of that is not the
        point here."""
        fake_shell.on(when=lambda call: True)
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        iso = tmp_path / "x.iso"
        iso.write_bytes(b"iso")
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(CDROMS_THAT_NAME_THEIR_MEDIUM[kind][0],
                              tmp_path / "ws").replace("/isos/x.iso", str(iso)))

        _run_cli(["--conf", str(conf), "--runtime", runtime, "provision"])

        assert not [line for line in _errors(captured_logs) if "cdrom" in line]
        assert _registered()

    @pytest.mark.parametrize("vm, at", [
        ("        cdroms: [inst]\n", 0),
        ("        boot_order: [cdrom, hd]\n        cdroms: [inst]\n", 0),
        ("        boot_order: [cdrom, hd]\n        cdroms:\n"
         "          - source: /isos/x.iso\n          - inst\n", 1)],
        ids=["a-cloned-vms-cdrom", "an-iso-boots-first", "an-iso-boots-second"])
    @pytest.mark.parametrize("iso", [
        "  inst:\n    checksum: sha256:00\n", "  inst: x.iso\n"],
        ids=["a-mapping-with-no-uri", "no-mapping"])
    def test_a_cdrom_naming_an_iso_with_no_uri_is_refused_by_provision_first(
            self, tmp_path, fake_shell, captured_logs, iso, vm, at):
        """provision met it as it fetched the ISO, once the project was
        registered and its networks defined; an ISO boot's first entry
        passed the boot's check, which looks only at the name."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([("clusters:\n", f"isos:\n{iso}clusters:\n"),
                               ("        hostname: vm01\n", _vm01(vm))], ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "local",
                                  "provision"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            f"invalid cdroms configuration: c1.vms.vm01.cdroms[{at}] names the "
            f"iso 'inst', whose isos: entry gives no uri (a cdrom names an "
            f"isos: entry, or gives its source:)"]
        assert fake_shell.calls == []
        assert not ws.exists()
        assert not _registered()

    @pytest.mark.parametrize("there, dry_run", [
        (False, True), (True, False), (True, True)],
        ids=["a-vm-to-add-dry-run", "a-vm-that-is-there",
             "a-vm-that-is-there-dry-run"])
    def test_a_cdrom_naming_an_iso_with_no_uri_is_refused_by_update_first(
            self, tmp_path, fake_shell, captured_logs, there, dry_run):
        """update met it as it cloned a VM to add, and a dry run exited 0; a
        VM already there failed on its own: "iso 'inst' has no 'uri'"."""
        fake_shell.on(when=lambda call: True)
        if there:
            fake_shell.on("virsh", "list", stdout="bprj__pairs__bprj_c1_vm01\n")
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([
            ("clusters:\n", "isos:\n  inst:\n    checksum: sha256:00\nclusters:\n"),
            ("        hostname: vm01\n", _vm01("        cdroms: [inst]\n"))], ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "local",
                                  "update", "-y",
                                  *(["--dry-run"] if dry_run else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "invalid cdroms configuration: c1.vms.vm01.cdroms[0] names the iso "
            "'inst', whose isos: entry gives no uri (a cdrom names an isos: "
            "entry, or gives its source:)"]
        assert fake_shell.calls == []
        assert not ws.exists()

    @pytest.mark.parametrize("verb", ["provision", "update"])
    def test_under_the_docker_runtime_an_iso_is_refused_for_the_runtime_first(
            self, tmp_path, fake_shell, captured_logs, starts, verb):
        """A VM that names an isos: entry cannot have it under the docker
        runtime, uri or not: that is said first, in its words, as before."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([
            ("clusters:\n", "isos:\n  inst:\n    checksum: sha256:00\nclusters:\n"),
            ("        hostname: vm01\n", _vm01("        cdroms: [inst, nope]\n"))],
            ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  verb, *(["-y"] if verb == "update" else [])])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [DOCKER_CONFIG_CHECKS["an-iso-boot"][1]]
        assert fake_shell.calls == []
        assert starts == []

    def test_a_cdrom_naming_no_iso_on_a_project_that_is_there_is_up(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, starts):
        """up on a project whose VMs are all there makes no VM and reads no
        cdrom: only a first up, which provisions, refuses it, with
        provision's other checks (once the listing has said nothing is
        there)."""
        domain = "bprj__pairs__bprj_c1_vm01"
        fake_shell.on(when=lambda call: True)
        fake_shell.on("virsh", "list", "--all", "--name", stdout=f"{domain}\n")
        fake_shell.on("virsh", "list", "--all",
                      stdout=f" Id   Name   State\n----\n 1    {domain}   running\n")
        monkeypatch.setattr(time, "sleep", lambda *_: None)
        monkeypatch.delenv("GATEWAYHOST", raising=False)
        changes, _said, _verbs = CONFIG_CHECKS["a-cdrom-naming-no-iso"]
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(changes, tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "--runtime", "local", "up"]) == 0
        assert _errors(captured_logs) == []

    def test_a_file_provision_cannot_write_is_found_once_the_workdirs_are_made(
            self, tmp_path, fake_shell, captured_logs, starts):
        """Whether a file can be written where it goes is the host's to say,
        and under the docker runtime the start makes the workdirs, or
        repairs one a container left root's: provision asks once it has."""
        fake_shell.on(when=lambda call: True)
        ws = tmp_path / "ws"
        (ws / "adir").mkdir(parents=True)
        # this runtime's: no question about the workdir
        (ws / ".boxman-runtime").write_text("docker-compose\n")
        conf = tmp_path / "conf.yml"
        conf.write_text(_with(
            [("  path: {ws}\n", "  path: {ws}\n  files:\n    adir: x\n")], ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", "docker",
                                  "provision"])

        assert (code, type(error)) == (2, ProvisionError)
        assert _errors(captured_logs) == [
            f"workspace.files: cannot write {ws}/adir: Is a directory"]
        assert starts == ["boxman-libvirt-pairs"]

    def test_a_check_made_before_the_start_is_not_made_again(
            self, project, fake_shell, captured_logs):
        """provision's checks are made once: what one of them warns of is
        said once, not again when provision itself comes to them."""
        conf = project()
        conf.write_text(conf.read_text().replace(
            "      vm01:\n        hostname: vm01\n", "      vm_01:\n"))

        _run_cli(["--conf", str(conf), "provision"])

        assert [record.getMessage() for record in captured_logs.records
                if "has no hostname:" in record.getMessage()] == [
            "c1.vms.vm_01 has no hostname:, and its key 'vm_01' has the label "
            "'vm_01'; labels use letters, digits and inner hyphens only, so the "
            "guest keeps its template's name; declare hostname: to name it"]

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("lab, argv, said", [
        *(("", ["netlab", *verb], NO_LAB)
          for verb in (["deploy"], ["destroy"], ["inspect"], ["ssh", "sw1"])),
        *((NAMELESS, ["netlab", *verb], "containerlab.lab_name is required")
          for verb in (["deploy"], ["destroy"], ["inspect"], ["ssh", "sw1"])),
        (TEMPLATED, ["netlab", "deploy"],
         "containerlab.topology.nodes.sw1.startup-config: template not "
         "found: {box}/configs/sw1.cfg.j2"),
        (LAB.format(enabled="true"), ["netlab", "ssh", "nope"],
         "node 'nope' not declared in lab 'lab1'"),
    ], ids=[*(f"no-lab-{verb}" for verb in ("deploy", "destroy", "inspect", "ssh")),
            *(f"no-lab-name-{verb}"
              for verb in ("deploy", "destroy", "inspect", "ssh")),
            "a-template-that-is-not-there-deploy", "a-node-it-has-not-ssh"])
    def test_a_lab_the_netlab_verbs_cannot_act_on_starts_nothing(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, lab,
            argv, said):
        """The verb refused it from the config and its arguments: under the
        docker runtime once the container had been started, and the workdirs
        made for it."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(PROJECT.format(ws=ws, adapters=ADAPTER) + lab)

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  *argv])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said.format(box=tmp_path)]
        assert fake_shell.calls == []
        assert starts == []
        assert not ws.exists()
        assert not (tmp_path / ".boxman").exists()

    @pytest.mark.parametrize("runtime", ["docker", "local"])
    @pytest.mark.parametrize("argv", ACTING_ON_VMS, ids=_typed)
    def test_a_cluster_with_no_workdir_is_refused_before_anything(
            self, tmp_path, fake_shell, captured_logs, starts, runtime, argv):
        """Its VMs are selected by its workdir: the verbs that act on them
        ended in a KeyError traceback, and deprovision in a line that said
        KeyError once it had listed the VMs. provision, up and update
        refused it already."""
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_with([("workspace:\n  path: {ws}\n", ""),
                               ("    workdir: {ws}/c1\n", "")], ws))

        code, error = _main_ends(["--conf", str(conf), "--runtime", runtime,
                                  *argv])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "clusters.c1 has no workdir: set its workdir, or workspace.path "
            "for one under it"]
        assert fake_shell.calls == []
        assert starts == []

    @pytest.mark.parametrize("verb", ["up", "provision"])
    @pytest.mark.parametrize("check", list(COMPOSE_CHECKS))
    def test_a_compose_file_the_generator_refuses_makes_nothing(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, verb,
            check):
        """The generator refused it as each cluster was brought up: on a
        first up once the project was registered and its files written, so
        the corrected provision needed --force."""
        monkeypatch.chdir(tmp_path)
        changes, said = COMPOSE_CHECKS[check]
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_compose_with(changes, ws))

        code, error = _main_ends(["--conf", str(conf), verb])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [said]
        assert fake_shell.calls == []
        assert not _registered()
        assert not ws.exists()

    @pytest.mark.parametrize("check", list(COMPOSE_CHECKS))
    def test_a_compose_file_the_generator_refuses_is_refused_on_a_project_there(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, check):
        """up on a registered project made the workspace files that were
        missing and the shared bridges first."""
        monkeypatch.chdir(tmp_path)
        fake_shell.on(when=lambda call: True)
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(_compose_with([], ws))
        assert _run_cli(["--conf", str(conf), "up"]) == 0
        assert _registered()
        changes, said = COMPOSE_CHECKS[check]
        conf.write_text(_compose_with(changes, ws))
        ran = len(fake_shell.calls)

        assert _run_cli(["--conf", str(conf), "up"]) == 2

        assert _errors(captured_logs) == [said]
        assert len(fake_shell.calls) == ran

    def test_a_mixed_projects_compose_file_is_checked_before_its_vms(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """Its docker-compose clusters come up after its VMs: the generator
        refused them once the VMs were made."""
        monkeypatch.chdir(tmp_path)
        ws = tmp_path / "ws"
        conf = tmp_path / "conf.yml"
        conf.write_text(
            "version: '2.0'\n" + PROJECT.format(ws=ws, adapters=ADAPTER)
            .replace("    vms:\n", "    boxes:\n")
            + "  c2:\n    provider: docker-compose\n    workdir: "
            f"{ws}/c2\n    boxes:\n      web:\n        command: sleep 1\n")

        code, error = _main_ends(["--conf", str(conf), "provision"])

        assert (code, type(error)) == (2, ConfigError)
        assert _errors(captured_logs) == [
            "box 'c2.web' must define 'image:' or 'build:'."]
        assert fake_shell.calls == []
        assert not _registered()

    def test_what_the_generator_warns_of_is_said_once(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """It makes the compose file once to check it, and once to write
        it: the first says nothing."""
        monkeypatch.chdir(tmp_path)
        fake_shell.on(when=lambda call: True)
        conf = tmp_path / "conf.yml"
        conf.write_text(_compose_with(
            [("        image: debian:12\n",
              "        image: debian:12\n        colour: blue\n")],
            tmp_path / "ws"))

        assert _run_cli(["--conf", str(conf), "up"]) == 0

        assert [record.getMessage() for record in captured_logs.records
                if "colour" in record.getMessage()] == [
            "box 'c1.web': ignoring unknown key(s) 'colour' — not part of the "
            "Phase-3 docker-compose box schema; use 'compose_extra:' to pass "
            "them through to the service."]

    @pytest.mark.parametrize("conf_text, app_text, argv, said", [
        (PROJECT.replace("project: pairs\n", ""), "runtime: local\n", ["up"],
         "{conf} names no project: add a line 'project: <name>'"),
        (PROJECT, "runtime: local\n", ["run", "hello"],
         "no 'tasks' section found in conf.yml. Define tasks or use --cmd "
         "for ad-hoc commands."),
        (PROJECT, "runtime: [unclosed\n", ["up"],
         "invalid YAML in {app}: expected ',' or ']', but got '<stream end>' "
         "at line 1, column 19"),
        (PROJECT, "runtime: podman\n", ["ps"],
         "unknown runtime 'podman', supported: local, docker, docker-compose"),
        (COMPOSE_ONLY, "runtime: docker\n", ["up"],
         "the docker-compose provider requires runtime 'local' (got "
         "'docker'). The 'docker-compose' runtime is libvirt-in-a-container "
         "— a different setting; see "
         "doc/docker-compose-provider/config-schema.md."),
        (COMPOSE_ONLY, "runtime: local\n", ["update"],
         "'update' needs update, which no selected cluster has "
         "(c1: docker-compose)"),
        (None, "runtime: local\n", ["--runtime", "docker", "storage", "pools"],
         "no project config found ({conf}): under the 'docker' runtime "
         "libvirt runs in a project's container, so run this beside that "
         "project's conf.yml"),
    ], ids=["no-project-name", "no-tasks", "boxman-yml-invalid",
            "an-unknown-runtime", "a-provider-the-runtime-does-not-run",
            "a-capability-no-cluster-has", "storage-pools-under-docker"])
    def test_a_refusal_leaves_no_cache_directory(
            self, tmp_path, fake_shell, captured_logs, starts, conf_text,
            app_text, argv, said):
        """The projects cache's directory was made as the manager was
        built, before any of these: it is made when the cache is written."""
        from boxman import config_cache

        conf, app = tmp_path / "conf.yml", tmp_path / "boxman.yml"
        if conf_text is not None:
            conf.write_text(conf_text.format(ws=tmp_path / "ws",
                                             adapters=ADAPTER))
        app.write_text(app_text)

        code, _error = _main_ends(["--conf", str(conf), "--boxman-conf",
                                   str(app), *argv])

        assert code == 2
        assert _errors(captured_logs) == [said.format(conf=conf, app=app)]
        assert fake_shell.calls == []
        assert not Path(config_cache.DEFAULT_CACHE_DIR).expanduser().exists()

    @pytest.mark.parametrize("conf_text, argv, said", [
        (COMPOSE_ONLY, ["--runtime", "docker", "up"],
         "the docker-compose provider requires runtime 'local' (got "
         "'docker'). The 'docker-compose' runtime is libvirt-in-a-container "
         "— a different setting; see "
         "doc/docker-compose-provider/config-schema.md."),
        (PROJECT.replace("  libvirt:\n", "  warpdrive:\n"), ["up"],
         "unknown provider type: 'warpdrive' (supported: docker-compose, "
         "libvirt, virtualbox)"),
        (PROJECT.replace("    use_sudo: false\n",
                         "    use_sudo: false\n    guest_clock_wait: -5\n"),
         ["up"],
         "guest_clock_wait in provider.libvirt (conf.yml) or "
         "providers.libvirt (boxman.yml) must be a number of seconds, 0 or "
         "more (0 asks the guest agent once, without waiting), not -5"),
        (COMPOSE_ONLY, ["update"],
         "'update' needs update, which no selected cluster has "
         "(c1: docker-compose)"),
        (None, ["import-image", "--uri", "file:///nowhere/manifest.json"],
         "manifest file not found: /nowhere/manifest.json"),
        (None, ["--runtime", "docker", "storage", "pools"],
         "no project config found ({conf}): under the 'docker' runtime "
         "libvirt runs in a project's container, so run this beside that "
         "project's conf.yml"),
    ], ids=["a-provider-the-runtime-does-not-run", "an-unknown-provider",
            "a-session-that-refuses-its-config", "a-capability-no-cluster-has",
            "a-manifest-that-is-not-there", "storage-pools-under-docker"])
    def test_a_refusal_with_no_boxman_yml_makes_none(
            self, tmp_path, fake_shell, captured_logs, starts, conf_text, argv,
            said):
        """With nothing at ~/.config/boxman/boxman.yml the default was
        written there as the app config was read, before any of these.
        It is written once they have been made: a command refused leaves
        nothing in HOME, and beside the conf.yml only its rendered copy,
        which a YAML error points into."""
        conf = tmp_path / "conf.yml"
        if conf_text is not None:
            conf.write_text(conf_text.format(ws=tmp_path / "ws",
                                             adapters=ADAPTER))

        code, _error = _main_ends(["--conf", str(conf), *argv])

        assert code == 2
        assert _errors(captured_logs) == [said.format(conf=conf)]
        assert fake_shell.calls == []
        assert starts == []
        assert list(Path(os.environ["HOME"]).iterdir()) == []
        assert sorted(path.name for path in tmp_path.iterdir()) == (
            ["conf.rendered.yml", "conf.yml"] if conf_text is not None else [])
