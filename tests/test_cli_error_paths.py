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

Each runs through ``main()``. Every command boxman runs succeeds and prints
nothing, unless a test says otherwise.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path

import pytest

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
