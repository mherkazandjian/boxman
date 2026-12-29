"""
``boxman control start --restore`` says, once, that it is going away.

The option applies an external ``<workdir>/<vm>.save`` written by a boxman
older than 2026-09-09. Saves have been libvirt managed saves since, which a
plain start restores, so the option and those files are to be removed. Until
then it works as it always did, and warns.
"""

from __future__ import annotations

import types
from unittest.mock import MagicMock, call

import pytest
from tests.conftest import make_bare_manager

from boxman.manager import BoxmanManager

pytestmark = pytest.mark.unit

WARNING = (
    "'boxman control start --restore' is deprecated: the option, and the "
    "external save file it applies (a <workdir>/<vm>.save written by boxman "
    "before 2026-09-09), will be removed in the release after the next one. "
    "Use 'boxman control save' or 'boxman down' instead: they write a "
    "libvirt managed save, which 'boxman control start' and 'boxman up' "
    "restore automatically, without this option.")


def test_restore_warns_once_and_the_start_is_what_it_was(monkeypatch):
    mgr = make_bare_manager({"project": "demo"})
    session, compose = MagicMock(), MagicMock()
    session.start_vm.return_value = True
    session.restore_vm.return_value = True
    compose.start_cluster.return_value = True
    monkeypatch.setattr(
        BoxmanManager, "_update_sessions_with_runtime", lambda self: None)
    monkeypatch.setattr(
        BoxmanManager, "_control_vm_targets",
        lambda self, cli_args: [("vm1", "/ws/c1"), ("vm2", "/ws/c1")])
    monkeypatch.setattr(
        BoxmanManager, "_select_dc_clusters",
        lambda self, cli_args: [("svc", {"boxes": {}})])
    monkeypatch.setattr(
        BoxmanManager, "session_for_vm", lambda self, name: session)
    monkeypatch.setattr(BoxmanManager, "_dc_session", lambda self, name: compose)

    # without the option: the VMs and the containers are started, and only
    # that the containers are is said here (a VM's line is its session's)
    mgr.start_vm(types.SimpleNamespace(vms="all", cluster=None, restore=False))
    assert session.mock_calls == [call.start_vm("vm1"), call.start_vm("vm2")]
    assert compose.mock_calls == [call.start_cluster("svc", {"boxes": {}})]
    assert mgr.logger.mock_calls == [call.status("cluster svc started")]

    for mock in (session, compose, mgr.logger):
        mock.reset_mock()

    # with it: each VM is restored, an old save file allowed, as before
    mgr.start_vm(types.SimpleNamespace(vms="all", cluster=None, restore=True))
    assert session.mock_calls == [
        call.restore_vm("vm1", "/ws/c1", allow_legacy=True),
        call.restore_vm("vm2", "/ws/c1", allow_legacy=True)]
    assert compose.mock_calls == [call.start_cluster("svc", {"boxes": {}})]
    assert mgr.logger.info.call_args_list == [call(
        "[svc] --restore has no docker-compose equivalent; starting containers")]
    mgr.logger.error.assert_not_called()
    # and the command says once, not once for each VM, that the option is
    # going away
    assert mgr.logger.warning.call_args_list == [call(WARNING)]
