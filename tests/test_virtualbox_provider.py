"""
Unit tests for the Phase 1 VirtualBox provider skeleton.

Phase 1 is skeleton / consolidation: the provider is wired, satisfies the
:class:`~boxman.abstract.providers.ProviderSession` protocol, and has a working
``VBoxManage`` command runner — but no per-VM/network/snapshot operation is
built yet. These tests pin that contract:

* the session satisfies the protocol (structural isinstance);
* construction is side-effect free (no shell-out — the core legacy bug);
* the command runner builds the expected string and *captures* output (the
  other core legacy bug — output capture was commented out);
* the runtime guard rejects any non-``local`` runtime;
* an operation that is not built yet raises ``VirtualBoxNotImplementedError``,
  which the CLI ends as one line and exit 2 (red-to-green target).

What a user sees at the command line is in ``test_virtualbox_project_cli.py``.

All external calls are mocked — no VBoxManage is invoked on any host.
"""

from __future__ import annotations

import shlex
import subprocess
from unittest.mock import patch

import pytest

from boxman.abstract.providers import ProviderSession
from boxman.exceptions import BoxmanError, ConfigError
from boxman.providers.virtualbox import VirtualBoxSession as VirtualBoxSessionExport
from boxman.providers.virtualbox.commands import VBoxManageCommand
from boxman.providers.virtualbox.session import (
    VirtualBoxNotImplementedError,
    VirtualBoxSession,
)

pytestmark = pytest.mark.unit


# canned VBoxManage fixtures -------------------------------------------------

LIST_VMS_FIXTURE = (
    '"ubuntu-20.04-vanilla" {8234b7cf-fc60-48ea-96e7-67aed359cca8}\n'
    '"centos8-minimal-base" {64e766ca-6630-4bfb-9aa9-c6b4c4c6c899}\n'
)

SHOWVMINFO_FIXTURE = (
    'name="myvm"\n'
    'UUID="79992a4d-7f9f-4557-9054-f5c9ac44538a"\n'
    'VMState="running"\n'
    'memory=2048\n'
)


def _completed(stdout: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(
        args=["VBoxManage"], returncode=returncode, stdout=stdout, stderr="")


# --- protocol ---------------------------------------------------------------

class TestProtocol:

    def test_session_satisfies_provider_session_protocol(self):
        session = VirtualBoxSession(config={"provider": {"virtualbox": {}}})
        assert isinstance(session, ProviderSession)

    def test_package_export_is_the_real_class(self):
        # __init__.py must export the real (non-empty) class
        assert VirtualBoxSessionExport is VirtualBoxSession
        assert isinstance(
            VirtualBoxSessionExport(config={}), ProviderSession)


# --- side-effect-free construction ------------------------------------------

class TestConstructionSideEffectFree:

    def test_init_does_not_shell_out(self):
        """The legacy __init__ eagerly ran ``vboxmanage natnetwork list``.
        The rewritten one must touch nothing external."""
        with patch("subprocess.run") as mock_run, \
                patch("subprocess.Popen") as mock_popen:
            VirtualBoxSession(config={"provider": {"virtualbox": {}}})
            mock_run.assert_not_called()
            mock_popen.assert_not_called()

    def test_command_construction_does_not_shell_out(self):
        with patch(
                "boxman.providers.virtualbox.commands.subprocess.run") as mock_run:
            VBoxManageCommand(provider_config={})
            mock_run.assert_not_called()

    def test_init_accepts_none_config(self):
        session = VirtualBoxSession()
        assert session.provider_config == {}
        assert isinstance(session, ProviderSession)


# --- config surface ---------------------------------------------------------

class TestConfigSurface:

    def test_update_provider_config_is_last_write_wins(self):
        """Same post-#110 semantics as the libvirt session: the constructor
        receives an already-merged config, and ``update_provider_config`` is
        a plain last-write-wins update (runtime metadata injection only)."""
        session = VirtualBoxSession(
            config={"provider": {"virtualbox": {"use_sudo": True}}})
        session.update_provider_config({"use_sudo": False, "vboxmanage_cmd": "vbm"})
        assert session.use_sudo is False
        assert session.provider_config["vboxmanage_cmd"] == "vbm"

    def test_uri_defaults_to_empty_string(self):
        session = VirtualBoxSession(config={})
        assert session.uri == ""
        session.uri = "something"
        assert session.uri == "something"

    def test_use_sudo_setter(self):
        session = VirtualBoxSession(config={})
        assert session.use_sudo is False
        session.use_sudo = True
        assert session.use_sudo is True

    def test_update_provider_config_with_runtime_is_noop(self):
        session = VirtualBoxSession(
            config={"provider": {"virtualbox": {"vboxmanage_cmd": "vbm"}}})
        before = session.provider_config
        assert session.update_provider_config_with_runtime() is None
        assert session.provider_config == before


# --- command runner ---------------------------------------------------------

class TestVBoxManageCommand:

    def test_build_command_default_binary(self):
        cmd = VBoxManageCommand(provider_config={})
        assert cmd.build_command("list", "vms") == "VBoxManage list vms"

    def test_build_command_with_sudo(self):
        cmd = VBoxManageCommand(provider_config={"use_sudo": True})
        assert cmd.build_command("list", "vms") == "sudo VBoxManage list vms"

    def test_build_command_custom_binary(self):
        cmd = VBoxManageCommand(provider_config={"vboxmanage_cmd": "vboxmanage"})
        assert cmd.build_command("list", "vms") == "vboxmanage list vms"

    def test_build_command_kwargs_rendering(self):
        cmd = VBoxManageCommand(provider_config={})
        built = cmd.build_command(
            "clonevm", "src", name="dst", register=True, uuid=None, live=False)
        # --name dst present, --register bare, uuid/live skipped
        assert built == "VBoxManage clonevm src --name dst --register"

    def test_build_command_quotes_all_data_tokens_once(self):
        binary = "/opt/VirtualBox Tools/VBoxManage"
        subcommand = "clone vm"
        source = 'src "blue"; $(touch /tmp/nope) | true'
        destination = "/tmp/VirtualBox VMs/node 'one'"
        cmd = VBoxManageCommand(provider_config={"vboxmanage_cmd": binary})

        built = cmd.build_command(
            subcommand, source, name=destination, register=True)

        assert shlex.split(built) == [
            binary,
            subcommand,
            source,
            "--name",
            destination,
            "--register",
        ]
        assert shlex.quote(source) in built
        assert shlex.quote(shlex.quote(source)) not in built

    def test_override_use_sudo(self):
        cmd = VBoxManageCommand(provider_config={"use_sudo": True}, override_use_sudo=False)
        assert cmd.build_command("list", "vms") == "VBoxManage list vms"

    def test_run_captures_output(self):
        """The single most important fix vs the legacy runner: stdout is
        actually populated (legacy left it None)."""
        cmd = VBoxManageCommand(provider_config={})
        with patch(
                "boxman.providers.virtualbox.commands.subprocess.run",
                return_value=_completed(stdout=LIST_VMS_FIXTURE)) as mock_run:
            result = cmd.run("list", "vms")

        assert result.stdout == LIST_VMS_FIXTURE
        assert result.stdout is not None
        # capture must be requested explicitly
        _, kwargs = mock_run.call_args
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        # command was split into argv
        args, _ = mock_run.call_args
        assert args[0] == ["VBoxManage", "list", "vms"]

    def test_run_preserves_quoted_command_path_and_values_as_argv(self):
        binary = "/opt/VirtualBox Tools/VBoxManage"
        cmd = VBoxManageCommand(provider_config={"vboxmanage_cmd": binary})
        with patch(
                "boxman.providers.virtualbox.commands.subprocess.run",
                return_value=_completed()) as mock_run:
            cmd.run("showvminfo", "node 01; echo nope", machinereadable=True)

        args, _ = mock_run.call_args
        assert args[0] == [
            binary,
            "showvminfo",
            "node 01; echo nope",
            "--machinereadable",
        ]

    def test_run_check_raises_on_nonzero(self):
        cmd = VBoxManageCommand(provider_config={})
        with patch(
                "boxman.providers.virtualbox.commands.subprocess.run",
                return_value=_completed(stdout="", returncode=1)):
            with pytest.raises(RuntimeError):
                cmd.run("startvm", "nope", check=True)

    def test_list_vms_parses_canned_fixture(self):
        cmd = VBoxManageCommand(provider_config={})
        with patch(
                "boxman.providers.virtualbox.commands.subprocess.run",
                return_value=_completed(stdout=LIST_VMS_FIXTURE)):
            vms = cmd.list_vms()
        assert vms == {
            "ubuntu-20.04-vanilla": "8234b7cf-fc60-48ea-96e7-67aed359cca8",
            "centos8-minimal-base": "64e766ca-6630-4bfb-9aa9-c6b4c4c6c899",
        }

    def test_parse_vms_handles_none(self):
        # the legacy failure mode (stdout None) must degrade gracefully
        assert VBoxManageCommand.parse_vms(None) == {}

    def test_parse_machinereadable(self):
        parsed = VBoxManageCommand.parse_machinereadable(SHOWVMINFO_FIXTURE)
        assert parsed["name"] == "myvm"
        assert parsed["VMState"] == "running"
        assert parsed["memory"] == "2048"

    def test_wrap_for_runtime_rejects_non_local(self):
        cmd = VBoxManageCommand(provider_config={"runtime": "docker-compose"})
        with pytest.raises(ValueError):
            cmd.run("list", "vms")


# --- runtime guard ----------------------------------------------------------

class TestRuntimeGuard:

    def test_local_runtime_is_allowed(self):
        from boxman.scripts.app import ensure_virtualbox_runtime_is_local
        assert ensure_virtualbox_runtime_is_local("local") is None

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose", "remote"])
    def test_non_local_runtime_raises_config_error(self, runtime):
        from boxman.scripts.app import ensure_virtualbox_runtime_is_local
        with pytest.raises(ConfigError):
            ensure_virtualbox_runtime_is_local(runtime)


# --- operations not built yet -----------------------------------------------

class TestOperationsNotBuiltYet:

    def _session(self):
        return VirtualBoxSession(config={"provider": {"virtualbox": {}}})

    @pytest.mark.parametrize(
        "call, operation, phase",
        [
            (lambda s: s.start_vm("vm"), "start_vm", 2),
            (lambda s: s.clone_vm("new", "src", {}, "/tmp"), "clone_vm", 2),
            (lambda s: s.define_network(name="net"), "define_network", 3),
            (lambda s: s.snapshot_take(vm_name="vm"), "snapshot_take", 4),
            (lambda s: s.import_image("file://m", "vm", "/tmp"), "import_image", 5),
            (lambda s: s.storage, "storage", 6),
        ],
    )
    def test_an_operation_is_refused_by_name_with_its_phase(
            self, call, operation, phase):
        with pytest.raises(VirtualBoxNotImplementedError) as exc:
            call(self._session())
        assert (exc.value.operation, exc.value.phase) == (operation, phase)
        assert str(exc.value) == (
            f"VirtualBox provider: {operation} lands in Phase {phase} — the "
            "virtualbox provider is Phase 1 (config surface only, "
            "non-functional)")

    def test_the_refusal_is_a_boxman_error(self):
        # so the CLI ends it as one line and exit 2, with no handler of its own
        assert issubclass(VirtualBoxNotImplementedError, BoxmanError)
        assert not issubclass(VirtualBoxNotImplementedError, NotImplementedError)

    def test_every_operation_is_refused_under_its_own_name(self):
        """Each is listed in the class by name, so none can be refused under
        another's, and what the session has is what ``hasattr`` says."""
        session = self._session()
        listed = {name: value for name, value in vars(VirtualBoxSession).items()
                  if type(value).__name__ == "_NotBuiltYet"}
        assert len(listed) == 38
        for name, entry in listed.items():
            assert entry.operation == name
            assert callable(getattr(session, name))
            with pytest.raises(VirtualBoxNotImplementedError) as exc:
                getattr(session, name)("anything", some="thing")
            assert (exc.value.operation, exc.value.phase) == (name, entry.phase)

    def test_what_the_manager_asks_for_with_hasattr(self):
        """The manager probes sessions for what they have. The answers decide
        which branch it takes, so they are part of the contract."""
        session = self._session()
        # asked for before use (manager_parts/images.py)
        assert hasattr(session, "vm_exists")
        assert hasattr(session, "template_disks_present")
        # the mixin's no-op, asked for by the manager
        assert hasattr(session, "update_provider_config_with_runtime")
        # libvirt-only: their absence is how the manager skips them
        for absent in ("plan_network", "reconcile_network_isolation",
                       "validate_guest_clock_wait", "eject_install_media",
                       "remove_pending_iso_overlays", "has_managed_save"):
            assert not hasattr(session, absent)

    def test_no_name_is_answered_that_is_not_listed(self):
        session = self._session()
        for name in ("no_such_operation", "undefine_network", "destroy_disks"):
            with pytest.raises(AttributeError):
                getattr(session, name)


# --- CLI dispatch -------------------------------------------------------------

class TestCliDispatch:
    """#85 item 28: an operation the virtualbox provider does not have, met
    mid-flow, must surface as a clean exit 2 with a Phase 1 message, not a raw
    traceback."""

    def test_virtualbox_stub_exits_2_with_message(self):
        from boxman.scripts import app
        with patch("boxman.scripts.app._main",
                   side_effect=VirtualBoxNotImplementedError("start_vm", 2)), \
                patch("boxman.scripts.app.log") as mock_log:
            with pytest.raises(SystemExit) as exc:
                app.main()
        assert exc.value.code == 2
        msg = mock_log.error.call_args.args[0]
        assert "start_vm lands in Phase 2" in msg
        assert "Phase 1" in msg
        assert "non-functional" in msg

    def test_unrelated_not_implemented_still_raises(self):
        """Only boxman's own errors end as one line; a NotImplementedError
        from anywhere keeps its traceback."""
        from boxman.scripts import app
        with patch("boxman.scripts.app._main",
                   side_effect=NotImplementedError("something else broke")):
            with pytest.raises(NotImplementedError, match="something else"):
                app.main()
