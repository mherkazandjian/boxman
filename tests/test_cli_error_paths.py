"""
A command that cannot do what it was asked ends in one line and exit 2,
having done nothing: ``main()`` reports a
:class:`~boxman.exceptions.BoxmanError` so. It does not end in a traceback
and exit 1, and it does not log an error and exit 0.

* ``boxman ssh`` with no VM named and no ``GATEWAYHOST``, as on any machine
  before the first ``up``, ended in a ``RuntimeError`` traceback; a name that
  could not be a host's, or an id ``boxman ps`` does not show, in a
  ``ValueError`` one.

Each runs through ``main()``. Every command boxman runs succeeds and prints
nothing, unless a test says otherwise.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from conftest import _run_cli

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
