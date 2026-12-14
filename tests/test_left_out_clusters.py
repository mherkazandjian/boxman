"""
A cluster whose provider cannot do what a sub-command needs is left out of
its work, and the sub-command acts on the rest; and what a provider can do
is asked of its spec, never of its session.

The project is libvirt's c1 beside VirtualBox's c2 (``TWO_VM_PROVIDERS`` of
``test_capabilities``), one VM each. VirtualBox's provider is Phase 1: every
operation its session names is a stub that refuses, so a run that asked it
anything would end in exit 2. These runs end in exit 0: VirtualBox's session
was asked nothing.

The second half asks the manager directly, with a stand-in session that
answers whatever it is asked (a ``MagicMock``, where ``hasattr`` is always
true): what it is not asked shows that the spec decided.
"""

from __future__ import annotations

import ast
import logging
import pathlib
import queue
import re
from typing import Any
from unittest.mock import MagicMock

import pytest

import boxman
from boxman.manager import BoxmanManager
from conftest import make_bare_manager
from fakes.sessions import session_double
from test_capabilities import TWO_VM_PROVIDERS
from test_cluster_sessions import Libvirt, _errors, _in_process, _run

pytestmark = pytest.mark.unit

VM1 = "bprj__pairs__bprj_c1_vm01"
VM2 = "bprj__pairs__bprj_c2_vm01"
SKIPPED = "'update' needs update, which c2 (virtualbox) does not have: skipped"


@pytest.fixture(autouse=True)
def workers_here(monkeypatch):
    """``_run_parallel``'s workers in this process, so the fake shell sees
    every command they run (as in ``test_cluster_sessions``)."""
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _in_process)
    monkeypatch.setattr("boxman.manager_parts.vms.Queue", queue.Queue)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


def _warnings(captured_logs) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno == logging.WARNING]


def _virsh_names(fake_shell) -> set[str]:
    """Every word of every virsh command that ran."""
    return {word for call in fake_shell.runs("virsh") for word in call.argv}


class TestUpdate:
    """``update`` on libvirt's c1 beside VirtualBox's c2: c2 is left out,
    and c1 is updated. It used to be refused whole, with no flag to leave
    c2 out."""

    @pytest.fixture(autouse=True)
    def no_ssh_step(self, monkeypatch):
        """update's last step, its ssh access, is not the subject"""
        monkeypatch.setattr(BoxmanManager, "setup_ssh_access",
                            lambda self, fresh=(): None)

    def test_the_vm_of_the_cluster_that_can_is_changed(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        host = Libvirt(str(tmp_path / "ws" / "c1"), {VM1: "running"})
        fake_shell.on("virsh", does=host.virsh)
        project = TWO_VM_PROVIDERS.replace(
            "        hostname: vm01\n",
            "        hostname: vm01\n        memory: 4096\n", 1)

        assert _run(tmp_path, monkeypatch, project, "-v", "update") == 0, \
            _errors(captured_logs)

        assert len(host.defined) == 1
        assert f"<name>{VM1}</name>" in host.defined[0]
        assert SKIPPED in _warnings(captured_logs)
        assert VM2 not in _virsh_names(fake_shell)

    def test_only_the_new_vm_of_the_cluster_that_can_is_cloned(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """Neither VM is there yet. c2's is not cloned: VirtualBox's
        clone_vm is a stub that refuses."""
        host = Libvirt(str(tmp_path / "ws" / "c1"))
        fake_shell.on("virsh", does=host.virsh)
        cloned: list[set] = []

        def clone(manager, names):
            cloned.append(set(names))
            for name in names:
                host.domains[name] = "running"
        monkeypatch.setattr(BoxmanManager, "_clone_and_configure_new_vms",
                            clone)
        monkeypatch.setattr(BoxmanManager, "wait_for_vm_ips",
                            lambda self, names, max_wait=None: None)

        assert _run(tmp_path, monkeypatch, TWO_VM_PROVIDERS, "-v",
                    "update") == 0, _errors(captured_logs)

        assert cloned == [{VM1}]
        assert SKIPPED in _warnings(captured_logs)

    def test_a_vm_of_the_cluster_left_out_is_neither_changed_nor_removed(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """A domain of c2's name that libvirt has is still a VM the config
        names: left out, it is not taken for one removed from it."""
        host = Libvirt(str(tmp_path / "ws" / "c1"),
                       {VM1: "running", VM2: "running"})
        fake_shell.on("virsh", does=host.virsh)

        assert _run(tmp_path, monkeypatch, TWO_VM_PROVIDERS, "-v",
                    "update", "--yes") == 0, _errors(captured_logs)

        assert host.domains == {VM1: "running", VM2: "running"}
        assert not fake_shell.runs("virsh", "undefine")
        assert not any(VM2 in call.argv for call in fake_shell.runs("virsh")
                       if "list" not in call.argv)


class TestFinishInstall:

    def test_a_vm_named_of_the_cluster_left_out_is_not_said_to_be_missing(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """c2's VM is there, and left out with c2: the refusal is about
        c1's VM alone, which has no install-only media."""
        assert _run(tmp_path, monkeypatch, TWO_VM_PROVIDERS, "control",
                    "finish-install", "--vms", "c1_vm01,c2_vm01") == 2
        assert _errors(captured_logs) == [
            "control finish-install: vm c1/vm01 has no install-only media "
            "(no cdroms: entry with install_only: true), so it has no "
            "install to declare done -- nothing was ejected"]
        assert _warnings(captured_logs) == [
            "'control finish-install' needs install-media, which c2 "
            "(virtualbox) does not have: skipped"]
        assert fake_shell.calls == []


# --- what a provider can do is asked of its spec ----------------------------

def _two_providers(c2_provider: str, **c2) -> dict:
    """libvirt's c1 and *c2_provider*'s c2, one VM each."""
    return {
        "project": "pairs",
        "provider": {"libvirt": {}, c2_provider: {}},
        "clusters": {
            "c1": {"workdir": "/tmp/ws/c1", "vms": {"vm01": {}}},
            "c2": {"provider": c2_provider, "workdir": "/tmp/ws/c2", **c2},
        },
    }


def _manager(config: dict) -> tuple[BoxmanManager, Any, Any]:
    """A manager with a double of each provider's session: c1's, c2's."""
    first = session_double("libvirt")
    second = session_double(config["clusters"]["c2"]["provider"])
    mgr = make_bare_manager(config)
    mgr.register_session("libvirt", first)
    mgr.register_session(config["clusters"]["c2"]["provider"], second)
    return mgr, first, second


class TestAskedOfTheSpec:

    def test_a_virtualbox_vm_is_not_asked_for_a_managed_save(self):
        mgr, libvirt, virtualbox = _manager(
            _two_providers("virtualbox", vms={"vm01": {}}))
        libvirt.has_managed_save.return_value = False
        mgr._refuse_taking_managed_saves([VM1, VM2], "s1")
        mgr._refuse_managed_save_conflicts([(VM1, "s1"), (VM2, "s1")])
        # it has no such method to be asked for, nor anything else
        assert virtualbox.mock_calls == []
        assert [call.args for call in libvirt.has_managed_save.call_args_list] == [
            (VM1,), (VM1,)]

    def test_a_virtualbox_vms_install_media_are_not_asked_for(
            self, monkeypatch):
        install = {"cdroms": [{"name": "inst", "install_only": True}]}
        mgr, libvirt, virtualbox = _manager(
            _two_providers("virtualbox", vms={"vm01": dict(install)}))
        mgr.config["clusters"]["c1"]["vms"]["vm01"] = dict(install)
        monkeypatch.setattr(BoxmanManager, "_install_only_sources",
                            lambda self, vm_info: ["inst.iso"])
        libvirt.eject_install_media.return_value = MagicMock(
            held=[], failed=[])
        monkeypatch.setattr(BoxmanManager, "_forget_answer_iso",
                            lambda self, *args: [])
        assert mgr.eject_install_media() == []
        assert virtualbox.mock_calls == []
        assert libvirt.eject_install_media.call_args.args[0] == VM1

    def test_a_docker_compose_cluster_is_no_templates_user(self):
        """Its containers are made from Docker images: a template named as
        its base_image is neither looked for nor built."""
        config = _two_providers("docker-compose", base_image="tpl2-vm",
                                boxes={"web": {"image": "debian:12"}})
        config["clusters"]["c1"]["base_image"] = "tpl-vm"
        config["templates"] = {"tpl": {"name": "tpl-vm"},
                               "tpl2": {"name": "tpl2-vm"}}
        mgr, libvirt, compose = _manager(config)
        libvirt.vm_exists.return_value = True
        libvirt.template_disks_present.return_value = True
        mgr._virsh = MagicMock(side_effect=AssertionError("virsh asked"))
        assert mgr.ensure_templates_exist() is True
        assert [call.args for call in libvirt.vm_exists.call_args_list] == [
            ("tpl-vm",)]
        assert compose.mock_calls == []

    def test_a_virtualbox_cluster_is_no_templates_user(self):
        """VirtualBox builds no images yet: its session, whose vm_exists is
        a Phase 2 stub, is not asked for a template."""
        config = _two_providers("virtualbox", vms={"vm01": {}},
                                base_image="tpl-vm")
        config["templates"] = {"tpl": {"name": "tpl-vm"}}
        mgr, libvirt, virtualbox = _manager(config)
        assert mgr.ensure_templates_exist() is True
        virtualbox.vm_exists.assert_not_called()
        virtualbox.template_disks_present.assert_not_called()

    def test_a_cluster_left_out_is_no_templates_user(self):
        config = _two_providers("libvirt", vms={"vm01": {}})
        config["clusters"]["c2"]["base_image"] = "tpl-vm"
        config["templates"] = {"tpl": {"name": "tpl-vm"}}
        mgr = make_bare_manager(config)
        session = session_double()
        mgr.register_session("libvirt", session)
        mgr.leave_out({"c2"})
        assert mgr.ensure_templates_exist() is True
        session.vm_exists.assert_not_called()

    def test_no_session_keeps_the_networks_of_a_virtualbox_project(self):
        config = _two_providers("virtualbox", vms={"vm01": {}})
        del config["clusters"]["c1"]
        config["provider"] = {"virtualbox": {}}
        mgr = make_bare_manager(config, session_double())
        assert mgr._networks_session() is None
        assert mgr.reconcile_networks() == {}
        mgr.provider.plan_network.assert_not_called()

    def test_the_libvirt_session_keeps_them_beside_virtualbox(self):
        mgr, libvirt, _virtualbox = _manager(
            _two_providers("virtualbox", vms={"vm01": {}}))
        assert mgr._networks_session() is libvirt


class TestLeftOut:

    def test_the_selector_and_the_vm_clusters_leave_it_out(self):
        mgr = make_bare_manager(_two_providers("virtualbox", vms={"vm01": {}}))
        args = MagicMock(cluster=None, vms="all")
        assert [t[0] for t in mgr._select_vm_targets(args)] == [VM1, VM2]
        mgr.leave_out({"c2"})
        assert [t[0] for t in mgr._select_vm_targets(args)] == [VM1]
        assert [t[0] for t in mgr._select_vm_targets(
            args, with_left_out=True)] == [VM1, VM2]
        assert list(mgr._vm_clusters) == ["c1"]
        assert mgr._vm_names_left_out() == {VM2}

    def test_its_networks_are_still_declared(self):
        """Left out of one command, its networks are not orphans."""
        config = _two_providers("libvirt", vms={"vm01": {}},
                                networks={"mgmt": {}})
        mgr = make_bare_manager(config)
        before = mgr._declared_network_names()
        mgr.leave_out({"c2"})
        assert mgr._declared_network_names() == before
        assert len(before) == 1


def test_no_session_is_asked_whether_it_has_a_method():
    """"Capabilities, not probes": outside ``providers/`` and ``runtime/``,
    no ``hasattr`` or ``getattr`` is taken of a session. What a provider can
    do is in its spec (``cluster_can``); what every session has, the
    protocol says (``ProviderSession``). There were thirteen."""
    root = pathlib.Path(boxman.__file__).parent
    probes = []
    for path in sorted(root.rglob("*.py")):
        where = path.relative_to(root).as_posix()
        if where.startswith(("providers/", "runtime/")):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("hasattr", "getattr") and node.args):
                of = ast.unparse(node.args[0])
                if "session" in of or re.fullmatch(r"\w+\.provider", of):
                    probes.append(f"{where}:{node.lineno} {node.func.id}({of}, ...)")
    assert probes == []
