"""
Which of a project's VMs exist, and in what state, as each cluster's session
says.

The manager used to ask one ``virsh`` of its own, built from the project's
libvirt block whatever the cluster, and to filter that one host-wide listing
by name: ``ps``, the existing VMs ``provision`` refuses, the states ``up`` and
``down`` decide from, and the confirmation that a teardown left nothing. Now
each asks the session of the clusters whose VMs it reads, once per session,
and only a session whose provider has ``units``: libvirt's. A VirtualBox
cluster's VMs are not read through libvirt any more; they read as not there,
which is what libvirt said of them on any real host.
"""

from __future__ import annotations

import json
import logging

import pytest

from boxman.exceptions import ProvisionError
from boxman.providers.libvirt.session import LibVirtSession
from boxman.utils.shell import ENGLISH
from conftest import _run_cli, in_german, make_bare_manager, virsh_in_english
from fakes.sessions import session_double
from test_capabilities import COMPOSE, COMPOSE_NAMED, LIBVIRT, MIXED, TWO_VM_PROVIDERS, VIRTUALBOX

pytestmark = pytest.mark.unit

PRJ = "bprj__pairs__bprj"
VM1, VM2 = f"{PRJ}_c1_vm01", f"{PRJ}_c2_vm01"

#: compose named first, so its session is the default one; c1 is libvirt by
#: its own provider: key (as in the C3b/C4 matrix)
MIXED_COMPOSE_FIRST = (
    MIXED.replace("provider:\n  libvirt:\n",
                  "provider:\n  docker-compose: {}\n  libvirt:\n")
    .replace("  c1:\n    workdir", "  c1:\n    provider: libvirt\n    workdir"))
assert MIXED_COMPOSE_FIRST != MIXED


def _c2_first(project: str) -> str:
    """*project* with its cluster c2 before c1 in the config."""
    head, clusters = project.split("clusters:\n")
    c1, c2 = clusters.split("  c2:\n")
    return head + "clusters:\n  c2:\n" + c2 + c1


def table(*rows: tuple[str, str, str]) -> str:
    """``virsh list --all`` printing *rows* of (Id, name, state)."""
    return (" Id   Name                         State\n"
            "-------------------------------------------\n"
            + "".join(f" {i:<4} {name:<28} {state}\n" for i, name, state in rows))


def containers(project: str, state: str) -> str:
    """``docker compose ps --format json`` for the one service, ``web``."""
    return json.dumps({"Name": f"{project}-web-1", "Service": "web",
                       "State": state, "Health": "", "Publishers": []}) + "\n"


def ps(tmp_path, monkeypatch, capsys, project, *flags) -> str:
    """What ``boxman ps <flags>`` prints for *project*, through ``main()``."""
    conf, app_conf = tmp_path / "conf.yml", tmp_path / "boxman.yml"
    conf.write_text(project.replace("{ws}", str(tmp_path / "ws")))
    app_conf.write_text("runtime: local\n")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    assert _run_cli(["--conf", str(conf), "--boxman-conf", str(app_conf),
                     "ps", *flags]) == 0
    return capsys.readouterr().out


class TestPs:
    """``ps`` and ``ps --json``, each byte for byte as before the move."""

    def test_libvirt(self, tmp_path, monkeypatch, capsys, fake_shell):
        fake_shell.on("virsh", "list", "--all", stdout=table(("3", VM1, "running")))
        assert ps(tmp_path, monkeypatch, capsys, LIBVIRT) == (
            "Id  Cluster  Name  Provider  State  \n"
            "--  -------  ----  --------  -------\n"
            "0   c1       vm01  libvirt   running\n")
        assert ps(tmp_path, monkeypatch, capsys, LIBVIRT, "--json", "-p") == json.dumps([
            {"id": 0, "cluster": "c1", "vm": "vm01", "provider": "libvirt",
             "state": "running", "virsh_id": "3", "virsh_name": VM1}],
            indent=2) + "\n"
        assert [call.command for call in fake_shell.calls] == [
            f"{ENGLISH} virsh -c qemu:///system list --all"] * 2

    def test_a_german_hosts_libvirt_is_read_in_english(
            self, tmp_path, monkeypatch, capsys, fake_shell):
        """virsh speaks the host's language unless it is asked for English:
        ``ps --json`` gave a script that looks for ``shut off`` the German
        word instead."""
        fake_shell.on("virsh", "list", "--all",
                      stdout=table(("-", VM1, "shut off")))
        fake_shell.on("virsh", "list", "--all",
                      when=lambda call: not virsh_in_english(call),
                      stdout=in_german(table(("-", VM1, "shut off"))))
        assert ps(tmp_path, monkeypatch, capsys, LIBVIRT, "--json") == json.dumps([
            {"id": 0, "cluster": "c1", "vm": "vm01", "provider": "libvirt",
             "state": "shut off"}], indent=2) + "\n"

    def test_a_vm_libvirt_does_not_list_is_not_created(
            self, tmp_path, monkeypatch, capsys, fake_shell):
        fake_shell.on("virsh", "list", "--all", stdout=table())
        assert ps(tmp_path, monkeypatch, capsys, LIBVIRT, "-p").splitlines()[-1] == (
            f"0   c1       vm01  libvirt   not created  -         {VM1}")

    def test_a_listing_that_fails_is_not_created_and_says_nothing(
            self, tmp_path, monkeypatch, capsys, fake_shell):
        fake_shell.on("virsh", "list", "--all", stderr="error: no connection",
                      code=1)
        assert ps(tmp_path, monkeypatch, capsys, LIBVIRT, "--json") == json.dumps([
            {"id": 0, "cluster": "c1", "vm": "vm01", "provider": "libvirt",
             "state": "not created"}], indent=2) + "\n"

    @pytest.mark.parametrize("project", [COMPOSE, COMPOSE_NAMED],
                             ids=["no-provider-section", "provider-named"])
    def test_docker_compose(self, tmp_path, monkeypatch, capsys, fake_shell,
                            project):
        fake_shell.on("env", "compose", "ps",
                      stdout=containers("pairs_c1", "running"))
        assert ps(tmp_path, monkeypatch, capsys, project) == (
            "Id  Cluster  Name  Provider        State  \n"
            "--  -------  ----  --------------  -------\n"
            "-   c1       web   docker-compose  running\n")
        assert fake_shell.runs("virsh") == []

    @pytest.mark.parametrize("project", [MIXED, MIXED_COMPOSE_FIRST],
                             ids=["libvirt-first", "compose-first"])
    def test_mixed(self, tmp_path, monkeypatch, capsys, fake_shell, project):
        fake_shell.on("virsh", "list", "--all", stdout=table(("-", VM1, "shut off")))
        fake_shell.on("env", "compose", "ps",
                      stdout=containers("pairs_c2", "exited"))
        assert ps(tmp_path, monkeypatch, capsys, project, "-p") == (
            "Id  Cluster  Name  Provider        State     Virsh Id  "
            "Virsh Name               \n"
            "--  -------  ----  --------------  --------  --------  "
            "-------------------------\n"
            f"0   c1       vm01  libvirt         shut off  -         {VM1}\n"
            "-   c2       web   docker-compose  exited    -         "
            "-                        \n")
        assert len(fake_shell.runs("virsh", "list")) == 1

    def test_virtualbox(self, tmp_path, monkeypatch, capsys, fake_shell):
        """Its session reads no VM yet; no command is run for it."""
        assert ps(tmp_path, monkeypatch, capsys, VIRTUALBOX, "--json") == json.dumps([
            {"id": 0, "cluster": "c1", "vm": "vm01", "provider": "virtualbox",
             "state": "not created"}], indent=2) + "\n"
        assert fake_shell.calls == []

    def test_a_virtualbox_vm_is_not_read_through_libvirt(
            self, tmp_path, monkeypatch, capsys, fake_shell):
        """libvirt beside VirtualBox: one listing, of libvirt's VMs. A libvirt
        domain named like the VirtualBox VM used to give that VM its state."""
        fake_shell.on("virsh", "list", "--all", stdout=table(
            ("1", VM1, "running"), ("2", VM2, "running")))
        assert ps(tmp_path, monkeypatch, capsys, TWO_VM_PROVIDERS).splitlines()[2:] == [
            "0   c1       vm01  libvirt     running    ",
            "1   c2       vm01  virtualbox  not created"]
        assert len(fake_shell.runs("virsh", "list")) == 1

    @pytest.mark.parametrize("project, text, records", [
        (_c2_first(MIXED),
         "Id  Cluster  Name  Provider        State  \n"
         "--  -------  ----  --------------  -------\n"
         "0   c1       vm01  libvirt         running\n"
         "-   c2       web   docker-compose  running\n",
         [{"id": 0, "cluster": "c1", "vm": "vm01", "provider": "libvirt",
           "state": "running"},
          {"id": "-", "cluster": "c2", "vm": "web",
           "provider": "docker-compose", "state": "running"}]),
        (_c2_first(TWO_VM_PROVIDERS),
         "Id  Cluster  Name  Provider    State      \n"
         "--  -------  ----  ----------  -----------\n"
         "0   c2       vm01  virtualbox  not created\n"
         "1   c1       vm01  libvirt     running    \n",
         [{"id": 0, "cluster": "c2", "vm": "vm01", "provider": "virtualbox",
           "state": "not created"},
          {"id": 1, "cluster": "c1", "vm": "vm01", "provider": "libvirt",
           "state": "running"}]),
    ], ids=["docker-compose-first", "virtualbox-first"])
    def test_a_libvirt_cluster_after_one_of_another_kind(
            self, tmp_path, monkeypatch, capsys, fake_shell, project, text,
            records):
        """Its VM is asked of its own session, not of the session of the
        cluster the config names first."""
        fake_shell.on("virsh", "list", "--all", stdout=table(("3", VM1, "running")))
        fake_shell.on("env", "compose", "ps",
                      stdout=containers("pairs_c2", "running"))
        assert ps(tmp_path, monkeypatch, capsys, project) == text
        assert ps(tmp_path, monkeypatch, capsys, project, "--json") == (
            json.dumps(records, indent=2) + "\n")
        assert len(fake_shell.runs("virsh", "list")) == 2

    def test_one_listing_for_the_clusters_of_one_session(
            self, tmp_path, monkeypatch, capsys, fake_shell):
        two = LIBVIRT.replace("clusters:\n", "clusters:\n  c0:\n    workdir: "
                              "{ws}/c0\n    vms:\n      vm01: {}\n")
        fake_shell.on("virsh", "list", "--all", stdout=table(("-", VM1, "paused")))
        rows = ps(tmp_path, monkeypatch, capsys, two).splitlines()[2:]
        assert rows == ["0   c0       vm01  libvirt   not created",
                        "1   c1       vm01  libvirt   paused     "]
        assert len(fake_shell.calls) == 1


# --- each reader, on a bare manager ------------------------------------------

def _manager(clusters: dict, provider=None) -> tuple:
    """A manager with a libvirt double and a VirtualBox double, registered
    under their provider types. VirtualBox's is registered first, so it is
    the default session: one that reads no VM."""
    config = {"project": "pairs",
              "provider": provider or {"libvirt": {}, "virtualbox": {}},
              "clusters": clusters}
    mgr = make_bare_manager(config)
    libvirt, virtualbox = session_double("libvirt"), session_double("virtualbox")
    mgr.register_session("virtualbox", virtualbox)
    mgr.register_session("libvirt", libvirt)
    assert mgr.provider is virtualbox
    return mgr, libvirt, virtualbox


TWO = {"c1": {"workdir": "/w/c1", "vms": {"vm01": {}}},
       "c2": {"provider": "virtualbox", "workdir": "/w/c2", "vms": {"vm01": {}}}}


class TestEachReaderAsksTheClustersSession:

    def test_the_states_up_decides_from(self):
        mgr, libvirt, virtualbox = _manager(TWO)
        libvirt.unit_states.return_value = {VM1: ("-", "managedsave")}
        assert mgr._get_vm_states() == {VM1: "managedsave"}
        libvirt.unit_states.assert_called_once_with([VM1], managed_save=True)
        assert virtualbox.mock_calls == []

    def test_a_failed_read_of_the_states_is_raised(self):
        mgr, libvirt, _virtualbox = _manager(TWO)
        libvirt.unit_states.side_effect = ProvisionError("could not query")
        with pytest.raises(ProvisionError, match="could not query"):
            mgr._get_vm_states()
        assert mgr._vm_states_if_known() is None

    def test_the_vms_provision_finds(self):
        mgr, libvirt, virtualbox = _manager(TWO)
        libvirt.unit_names.return_value = [VM1, "someone-elses"]
        assert mgr._find_existing_project_vms() == [VM1]
        assert virtualbox.mock_calls == []

    def test_a_failed_listing_finds_none_and_says_so(self):
        mgr, libvirt, _virtualbox = _manager(TWO)
        libvirt.unit_names.side_effect = ProvisionError("no connection")
        assert mgr._find_existing_project_vms() == []
        assert mgr._find_all_existing_project_vms() == []
        assert [call.args[0] for call in mgr.logger.warning.call_args_list] == [
            "could not query existing VMs via virsh"] * 2

    def test_every_vm_of_the_project_the_config_names_or_not(self):
        mgr, libvirt, _virtualbox = _manager(TWO)
        libvirt.unit_names.return_value = [VM1, f"{PRJ}_c1_gone", "other"]
        assert mgr._find_all_existing_project_vms() == [VM1, f"{PRJ}_c1_gone"]

    @pytest.mark.parametrize("names, confirmed", [
        (["other"], (True, "")),
        ([VM1, f"{PRJ}_c1_gone"], (False, f"VMs are still defined: "
                                          f"{PRJ}_c1_gone, {VM1}")),
    ], ids=["none-left", "two-left"])
    def test_the_teardown_is_confirmed_by_the_listing(self, names, confirmed):
        mgr, libvirt, _virtualbox = _manager(TWO)
        libvirt.unit_names.return_value = names
        assert mgr._confirm_project_torn_down() == confirmed

    def test_a_teardown_is_not_confirmed_by_a_failed_listing(self):
        mgr, libvirt, _virtualbox = _manager(TWO)
        libvirt.unit_names.side_effect = ProvisionError("no connection")
        assert mgr._confirm_project_torn_down() == (
            False, "could not query libvirt to confirm the teardown completed")

    def test_a_cluster_left_out_is_not_asked(self):
        mgr, libvirt, _virtualbox = _manager(
            {**TWO, "c3": {"workdir": "/w/c3", "vms": {"vm01": {}}}})
        mgr.leave_out({"c3"})
        libvirt.unit_states.return_value = {}
        mgr._get_vm_states()
        libvirt.unit_states.assert_called_once_with([VM1], managed_save=True)

    def test_a_libvirt_cluster_after_a_virtualbox_one_is_asked_of_libvirt(self):
        """The config names the VirtualBox cluster first."""
        mgr, libvirt, virtualbox = _manager({"c2": TWO["c2"], "c1": TWO["c1"]})
        libvirt.unit_states.return_value = {VM1: ("1", "running")}
        libvirt.unit_names.return_value = [VM1]
        assert mgr._get_vm_states() == {VM1: "running"}
        assert mgr._find_existing_project_vms() == [VM1]
        assert mgr._confirm_project_torn_down() == (
            False, f"VMs are still defined: {VM1}")
        assert virtualbox.mock_calls == []

    def test_clusters_of_one_session_are_asked_together(self):
        mgr, libvirt, _virtualbox = _manager(
            {"c0": {"workdir": "/w/c0", "vms": {"a": {}, "b": {}}}, **TWO})
        libvirt.unit_names.return_value = []
        mgr._find_existing_project_vms()
        mgr._confirm_project_torn_down()
        assert libvirt.unit_names.call_count == 2
        libvirt.unit_states.return_value = {}
        mgr._get_vm_states()
        libvirt.unit_states.assert_called_once_with(
            [f"{PRJ}_c0_a", f"{PRJ}_c0_b", VM1], managed_save=True)


class TestAProjectWithNoClusterThatReadsItsVMs:

    def test_virtualbox_alone_is_asked_nothing(self):
        mgr, _libvirt, virtualbox = _manager(
            {"c2": TWO["c2"]}, provider={"virtualbox": {}})
        assert mgr._get_vm_states() == {}
        assert mgr._vm_states_if_known() is None
        assert mgr._find_existing_project_vms() == []
        assert mgr._confirm_project_torn_down() == (True, "")
        assert virtualbox.mock_calls == []

    def test_a_compose_only_project_with_no_provider_section_asks_libvirt(self):
        """A VM the config no longer names is the default session's, which
        is libvirt's when no provider: section names another."""
        mgr = make_bare_manager({"project": "pairs", "clusters": {
            "c1": {"provider": "docker-compose", "boxes": {"web": {}}}}})
        default = session_double("libvirt")
        mgr.provider = default
        mgr.register_session("docker-compose", session_double("docker-compose"))
        default.unit_names.return_value = [f"{PRJ}_c1_gone"]
        assert mgr._confirm_project_torn_down() == (
            False, f"VMs are still defined: {PRJ}_c1_gone")

    def test_one_that_names_docker_compose_asks_no_session(self):
        mgr = make_bare_manager({"project": "pairs",
                                 "provider": {"docker-compose": {}},
                                 "clusters": {"c1": {"boxes": {"web": {}}}}})
        compose = session_double("docker-compose")
        mgr.provider = compose
        assert mgr._confirm_project_torn_down() == (True, "")
        assert mgr._find_all_existing_project_vms() == []
        assert compose.mock_calls == []


# --- the libvirt session's answer -------------------------------------------

def _session() -> LibVirtSession:
    return LibVirtSession({"provider": {"libvirt": {"uri": "qemu:///system"}}})


class TestTheLibvirtSessionsAnswer:

    def test_the_names_of_every_domain(self, fake_shell):
        fake_shell.on("virsh", "list", "--all", "--name",
                      stdout=f"{VM1}\n\nother\n")
        assert _session().unit_names() == [VM1, "other"]

    def test_a_listing_that_fails_is_raised_with_what_virsh_said(self, fake_shell):
        fake_shell.on("virsh", "list", "--all", "--name",
                      stderr="error: no connection\n", code=1)
        with pytest.raises(ProvisionError) as raised:
            _session().unit_names()
        assert str(raised.value) == ("could not list the domains via virsh "
                                     "(exit 1): error: no connection")

    def test_the_uuid_of_the_names_asked_for(self, fake_shell):
        fake_shell.on("virsh", "list", "--all", "--uuid", "--name", stdout=(
            f"0D381ADE-3d0e-4868-92f9-acc00ca7595a {VM1}\n"
            f"8bcbdcb4-0679-4267-96ea-c08bcea48b06 other\n\n"))
        assert _session().unit_uuids([VM1, "absent"]) == {
            VM1: "0d381ade-3d0e-4868-92f9-acc00ca7595a"}
        assert [call.command for call in fake_shell.calls] == [
            f"{ENGLISH} virsh -c qemu:///system list --all --uuid --name"]

    def test_the_id_and_state_of_the_names_asked_for(self, fake_shell):
        fake_shell.on("virsh", "list", "--all", stdout=table(
            ("3", VM1, "running"), ("-", VM2, "shut off"), ("4", "other", "paused")))
        assert _session().unit_states([VM1, VM2, "absent"]) == {
            VM1: ("3", "running"), VM2: ("-", "shut off")}
        assert [call.command for call in fake_shell.calls] == [
            f"{ENGLISH} virsh -c qemu:///system list --all"]

    @pytest.mark.parametrize("spelled", ["shut off", "shutoff"])
    def test_a_managed_save_is_read_only_when_asked_for(self, fake_shell, spelled):
        fake_shell.on("virsh", "list", "--all", stdout=table(
            ("-", VM1, spelled), ("5", VM2, "running")))
        fake_shell.on("virsh", "list", "--all", "--with-managed-save", "--name",
                      stdout=f"{VM1}\n{VM2}\n")
        assert _session().unit_states([VM1, VM2]) == {
            VM1: ("-", spelled), VM2: ("5", "running")}
        assert _session().unit_states([VM1, VM2], managed_save=True) == {
            VM1: ("-", "managedsave"), VM2: ("5", "running")}
        assert len(fake_shell.runs("virsh", "--with-managed-save")) == 1

    def test_no_managed_save_query_when_none_asked_for_is_shut_off(self, fake_shell):
        fake_shell.on("virsh", "list", "--all", stdout=table(
            ("5", VM2, "running"), ("-", "other", "shut off")))
        assert _session().unit_states([VM2], managed_save=True) == {
            VM2: ("5", "running")}
        assert fake_shell.runs("virsh", "--with-managed-save") == []


# --- through main() -----------------------------------------------------------

def _boxman(tmp_path, monkeypatch, *argv) -> int:
    conf, app_conf = tmp_path / "conf.yml", tmp_path / "boxman.yml"
    conf.write_text(LIBVIRT.replace("{ws}", str(tmp_path / "ws")))
    app_conf.write_text("runtime: local\n")
    monkeypatch.chdir(tmp_path)
    return _run_cli(["--conf", str(conf), "--boxman-conf", str(app_conf), *argv])


class TestThroughMain:

    def test_provision_refuses_a_vm_its_session_lists(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        fake_shell.on("virsh", "list", "--all", "--name", stdout=f"{VM1}\n")
        fake_shell.on("virsh", "list", "--all", stdout=table(("1", VM1, "running")))
        fake_shell.on(when=lambda call: True)
        assert _boxman(tmp_path, monkeypatch, "provision") == 2
        assert [record.getMessage() for record in captured_logs.records
                if record.levelno >= logging.ERROR] == [
            f"cannot provision — existing VM(s): '{VM1}'. Use --force to "
            f"deprovision first and re-provision."]
