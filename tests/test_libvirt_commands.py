"""
Tests for central shell quoting in ``LibVirtCommandBase.build_command``
(#85 item 6).

Every positional argument and keyword VALUE that flows through
``build_command`` is quoted exactly once with ``shlex.quote``. Call sites
must therefore pass raw values (never pre-quoted), and anything needing
real shell constructs (pipes, redirects, ``&&``) must go through
``execute_shell``, which is intentionally not quoted.
"""

from __future__ import annotations

import contextlib
import shlex
from unittest.mock import MagicMock, patch

import pytest

from boxman.providers.libvirt.commands import (
    LibVirtCommandBase,
    VirshCommand,
    VirtCloneCommand,
    VirtInstallCommand,
    VirtSysprepCommand,
)
from boxman.utils.shell import ENGLISH
from fakes.shell import FakeShell

#: the words the English locale a virsh line starts with is
LOCALE = shlex.split(ENGLISH)
SHELL_RUN = "boxman.providers.libvirt.commands._shell_run"


def _result(stdout: str = "", ok: bool = True, stderr: str = "") -> MagicMock:
    r = MagicMock(name="invoke.Result")
    r.stdout = stdout
    r.stderr = stderr
    r.ok = ok
    r.failed = not ok
    r.return_code = 0
    return r


class TestVirshAnswersInEnglish:
    """boxman reads virsh's states, labels and tables as English text; a
    host with libvirt's translations installed printed them in its own
    language."""

    def test_its_line_sets_the_english_locale(self, fake_shell):
        fake_shell.on("virsh", "list")
        VirshCommand().execute("list", "--all")
        (call,) = fake_shell.calls
        assert call.assigned == {"LC_ALL": "C.UTF-8", "LANGUAGE": ""}
        assert call.argv == ["virsh", "-c", "qemu:///system", "list", "--all"]

    def test_before_sudo_which_still_runs_virsh_by_its_path(self, fake_shell):
        """A sudoers rule that lets virsh run without a password names it
        by its path: ``sudo env LC_ALL=... virsh`` would run env, which it
        does not name, and ``sudo LC_ALL=... virsh`` is refused where
        sudoers does not let the variable through. Set before sudo, the
        locale is in sudo's environment, which it filters by its rules."""
        fake_shell.on("virsh", "list")
        VirshCommand(provider_config={
            "use_sudo": True, "virsh_cmd": "/usr/bin/virsh"}).execute("list")
        (call,) = fake_shell.calls
        assert call.command == (
            "LC_ALL=C.UTF-8 LANGUAGE= sudo /usr/bin/virsh -c qemu:///system "
            "list")
        assert call.wrappers == ["LC_ALL=C.UTF-8", "LANGUAGE=", "sudo"]

    def test_under_the_docker_runtime_in_the_containers_shell(self, fake_shell):
        fake_shell.on("virsh", "list")
        VirshCommand(provider_config={
            "runtime": "docker-compose", "runtime_container": "ctr1"}
        ).execute("list")
        (call,) = fake_shell.calls
        assert call.container == "ctr1"
        assert call.wrappers == ["docker exec ctr1", "bash -c",
                                 "LC_ALL=C.UTF-8", "LANGUAGE="]

    def test_the_command_an_operator_copies_has_no_locale(self):
        """boxman's advice names a virsh command for a person, who reads
        virsh in their own language."""
        v = VirshCommand(provider_config={"use_sudo": True})
        assert v.shown("domstate", "vm 01") == (
            "sudo virsh -c qemu:///system domstate 'vm 01'")
        assert v.build_command("domstate", "vm 01") == (
            f"{ENGLISH} {v.shown('domstate', 'vm 01')}")


class TestBuildCommandQuoting:

    def test_value_with_spaces_is_single_token(self):
        cmd = VirshCommand().build_command("snapshot-create-as", "--domain",
                                           "vm 01")
        tokens = shlex.split(cmd)
        assert "vm 01" in tokens
        # exactly one layer of quoting: the raw value survives a round-trip
        assert tokens == [*LOCALE, "virsh", "-c", "qemu:///system",
                          "snapshot-create-as", "--domain", "vm 01"]

    def test_value_with_quotes_and_metachars_round_trips(self):
        nasty = 'a"b\'c;d|e&&f>g$(h)`i`'
        cmd = VirshCommand().build_command("dumpxml", nasty)
        assert shlex.split(cmd)[-1] == nasty
        # quoted exactly once — the quoted form appears verbatim
        assert shlex.quote(nasty) in cmd
        assert shlex.quote(shlex.quote(nasty)) not in cmd

    def test_kwarg_value_is_quoted(self):
        cmd = LibVirtCommandBase().build_command(file="/tmp/a b/c.qcow2")
        assert cmd == f"--file={shlex.quote('/tmp/a b/c.qcow2')}"
        # shlex.quote only quotes when needed, so flags stay untouched
        assert LibVirtCommandBase().build_command(size="50M") == "--size=50M"

    def test_kwarg_true_false_none_semantics_unchanged(self):
        cmd = LibVirtCommandBase().build_command(
            auto_clone=True, skip=False, missing=None)
        assert cmd == "--auto-clone"

    def test_safe_tokens_are_not_quoted(self):
        # quoting must be a no-op for ordinary values so existing command
        # strings (and their tests) stay byte-identical
        cmd = VirshCommand().build_command("domstate", "vm01", "--details")
        assert cmd == f"{ENGLISH} virsh -c qemu:///system domstate vm01 --details"

    def test_uri_is_quoted(self):
        v = VirshCommand(provider_config={"uri": "qemu+ssh://user@host/system"})
        assert f"-c {shlex.quote(v.uri)}" in v.build_command("list")

    def test_sudo_prefix_unchanged(self):
        # the locale before sudo, not after it: sudo's command stays virsh,
        # which is what a sudoers rule names
        v = VirshCommand(provider_config={"use_sudo": True})
        assert v.build_command("list").startswith(f"{ENGLISH} sudo virsh -c ")

    def test_virt_install_uri_kwarg_quoted_once(self):
        v = VirtInstallCommand(provider_config={"uri": "qemu:///system"})
        assert v.build_command() == "virt-install --connect=qemu:///system"

    def test_virt_clone_kwarg_value_with_space(self):
        v = VirtCloneCommand()
        cmd = v.build_command(original="src vm", name="new vm")
        tokens = shlex.split(cmd)
        assert "--original=src vm" in tokens
        assert "--name=new vm" in tokens

    def test_virt_sysprep_uses_configured_uri_and_only_machine_id(self):
        v = VirtSysprepCommand(provider_config={
            "uri": "qemu+ssh://user@host/system",
            "virt_sysprep_cmd": "/usr/local/bin/virt-sysprep",
        })
        cmd = v.build_command(domain="clone vm", operations="machine-id")
        assert shlex.split(cmd) == [
            "/usr/local/bin/virt-sysprep",
            "--domain=clone vm",
            "--operations=machine-id",
            "--connect=qemu+ssh://user@host/system",
        ]

    def test_virt_sysprep_is_noninteractive_without_timeout(self):
        v = VirtSysprepCommand(provider_config={"use_sudo": True})
        assert v.build_command(domain="vm01").startswith(
            "sudo -n virt-sysprep ")

    def test_virt_sysprep_timeout_runs_inside_runtime_and_under_sudo(self):
        v = VirtSysprepCommand(provider_config={"use_sudo": True})
        tokens = shlex.split(v.build_command(
            domain="vm01", execution_timeout=300))
        assert tokens[:7] == [
            "timeout", "--signal=TERM", "--kill-after=10s", "300s",
            "sudo", "-n", "virt-sysprep",
        ]

    @pytest.mark.parametrize("bad", [0, -1, True, False, "300", 1.5, [300]])
    def test_virt_sysprep_rejects_an_unusable_execution_timeout(self, bad):
        # a bad value must not reach `timeout`, which would either reject it
        # with a shell-level error or (for 0) run the sanitizer unbounded.
        # bools are excluded explicitly: True would otherwise render as `1s`
        from boxman.exceptions import ConfigError
        v = VirtSysprepCommand()
        with pytest.raises(ConfigError, match="positive integer"):
            v.build_command(domain="vm01", execution_timeout=bad)


class TestExecutePassesQuotedCommandToShell:

    def test_execute_quotes_before_shell_run(self):
        v = VirshCommand()
        with FakeShell() as shell:
            shell.on("virsh", "change-media")
            v.execute("change-media", "vm01", "hd c", "/iso/a b.iso")
        command = shell.ran("virsh").command
        tokens = shlex.split(command)
        assert tokens[:6] == [*LOCALE, "virsh", "-c", "qemu:///system",
                              "change-media"]
        assert "vm01" in tokens
        assert "hd c" in tokens
        assert "/iso/a b.iso" in tokens

    def test_timeout_is_runner_control_not_command_option(self):
        v = VirtSysprepCommand()
        with FakeShell() as shell:
            shell.on("timeout")
            v.execute(
                domain="vm01", operations="machine-id",
                execution_timeout=300, timeout=315)
        command = shell.ran("timeout").command
        tokens = shlex.split(command)
        assert tokens[:5] == [
            "timeout", "--signal=TERM", "--kill-after=10s", "300s",
            "virt-sysprep",
        ]
        assert "--execution-timeout=300" not in tokens
        assert shell.ran("timeout").kwargs["timeout"] == 315


class TestCallSiteAudit:
    """Pin the call-site fixes that central quoting required (#85 item 6)."""

    def test_agent_command_payload_not_double_quoted(self, tmp_path):
        # cloudinit._agent_command used to shlex.quote() the payload itself;
        # with central quoting that produced a double-quoted token
        from boxman.providers.libvirt.cloudinit import CloudInitTemplate
        t = CloudInitTemplate(
            template_name="tpl",
            image_path=str(tmp_path / "base.qcow2"),
            workdir=str(tmp_path / "workdir"),
            provider_config={"use_sudo": False, "uri": "qemu:///system"},
        )
        payload = '{"execute":"guest-exec","arguments":{"path":"/bin/cat"}}'
        with FakeShell() as shell:
            shell.on("virsh", "qemu-agent-command")
            t._agent_command(payload)
        command = shell.ran("virsh").command
        assert shlex.split(command)[-1] == payload
        assert shlex.quote(shlex.quote(payload)) not in command

    def test_snapshot_create_as_description_round_trips(self, tmp_path):
        # snapshot.create_snapshot used to pre-quote the description and
        # pass "--domain <vm>" as one token; both break under central quoting
        from boxman.providers.libvirt.snapshot import SnapshotManager
        sm = SnapshotManager({"use_sudo": False, "uri": "qemu:///system"})
        description = "taken before 'big' upgrade; rm -rf /"
        with patch.object(sm, "_flatten_cdrom_overlays"), \
             patch.object(sm, "_cdrom_diskspec_args", return_value=[]), \
             FakeShell() as shell:
            shell.on("virsh")
            assert sm.create_snapshot(
                "vm01", str(tmp_path), "snap1", description) is True
        command = shell.calls[-1].command
        tokens = shlex.split(command)
        assert tokens[:6] == [*LOCALE, "virsh", "-c", "qemu:///system",
                              "snapshot-create-as"]
        assert description in tokens

    def test_cdrom_diskspec_args_are_separate_tokens(self):
        from boxman.providers.libvirt.snapshot import SnapshotManager
        sm = SnapshotManager({"use_sudo": False})
        blklist = (
            "Type   Device  Target  Source\n"
            "file   cdrom   hdc     /iso/seed.iso\n"
            "file   disk    vda     /vms/vm.qcow2\n"
        )
        with patch.object(sm.virsh, "execute",
                          return_value=_result(stdout=blklist)):
            args = sm._cdrom_diskspec_args("vm01")
        assert args == ["--diskspec", "hdc,snapshot=no"]


class TestSharedDockerExecWrap:
    """One docker-exec wrap implementation shared by the runtime and the
    libvirt command layer (#85 item 9)."""

    def test_both_paths_produce_identical_output(self):
        from boxman.runtime.docker_compose import (
            DockerComposeRuntime,
            docker_exec_wrap,
        )
        cmd = "virsh -c qemu:///system domstate 'vm 01'"
        container = "boxman-libvirt-proj"

        rt = DockerComposeRuntime(config={"runtime_container": container})
        via_runtime = rt.wrap_command(cmd)

        v = VirshCommand(provider_config={
            "runtime": "docker-compose",
            "runtime_container": container,
        })
        via_command_layer = v._wrap_for_runtime(cmd)

        assert via_runtime == via_command_layer == docker_exec_wrap(cmd, container)
        expected_escaped = cmd.replace("'", "'\\''")
        assert via_runtime == (
            f"docker exec --user root {container} bash -c '{expected_escaped}'"
        )

    def test_single_quotes_escaped_identically(self):
        from boxman.runtime.docker_compose import (
            DockerComposeRuntime,
            docker_exec_wrap,
        )
        cmd = "echo 'a' && echo 'b'"
        rt = DockerComposeRuntime(config={"runtime_container": "c"})
        v = VirshCommand(provider_config={
            "runtime": "docker-compose", "runtime_container": "c"})
        assert rt.wrap_command(cmd) == v._wrap_for_runtime(cmd) \
            == docker_exec_wrap(cmd, "c")

    def test_missing_container_is_hard_error(self):
        # used to silently fall back to 'boxman-libvirt-default', exec'ing
        # into the wrong container
        import pytest

        from boxman.exceptions import ConfigError
        v = VirshCommand(provider_config={"runtime": "docker-compose"})
        with pytest.raises(ConfigError, match="runtime_container"):
            v._wrap_for_runtime("virsh list --all")

    def test_missing_container_raises_through_execute(self):
        import pytest

        from boxman.exceptions import ConfigError
        v = VirshCommand(provider_config={"runtime": "docker-compose"})
        with pytest.raises(ConfigError):
            v.execute("list", "--all")

    def test_local_runtime_needs_no_container(self):
        v = VirshCommand(provider_config={"runtime": "local"})
        assert v._wrap_for_runtime("virsh list") == "virsh list"

    def test_virt_sysprep_uses_the_shared_docker_wrapper(self):
        v = VirtSysprepCommand(provider_config={
            "runtime": "docker-compose",
            "runtime_container": "boxman-libvirt-demo",
        })
        wrapped = v._wrap_for_runtime(
            v.build_command(domain="vm01", operations="machine-id"))
        assert wrapped.startswith(
            "docker exec --user root boxman-libvirt-demo bash -c '")
        assert "virt-sysprep" in wrapped
        assert "--operations=machine-id" in wrapped


class TestPrivilegedShellCommands:
    """``execute_shell(privileged=True)`` is for commands that need root
    wherever they run (iptables, ``ip link set``). Its sudo decision comes
    from the execution context, not from ``use_sudo``, which describes virsh
    and is rightly ``false`` for a libvirt-group user (#181)."""

    @staticmethod
    def _issued(provider_config: dict, euid: int,
                command: str = "iptables -S INPUT") -> str:
        v = VirshCommand(provider_config=provider_config)
        with FakeShell() as shell, \
             patch("boxman.providers.libvirt.commands.os.geteuid",
                   return_value=euid):
            # whatever the command is given as: these tests are about that
            shell.on(when=lambda call: True)
            v.execute_shell(command, warn=True, privileged=True)
        return shell.calls[-1].command

    @pytest.mark.parametrize("provider_config",
                             [{}, {"use_sudo": False}, {"use_sudo": True}])
    def test_a_non_root_local_process_is_prefixed_whatever_use_sudo_says(
            self, provider_config):
        assert self._issued(provider_config, euid=1000) == \
            "sudo iptables -S INPUT"

    @pytest.mark.parametrize("provider_config",
                             [{"use_sudo": False}, {"use_sudo": True}])
    def test_root_is_not_prefixed(self, provider_config):
        assert self._issued(provider_config, euid=0) == "iptables -S INPUT"

    @pytest.mark.parametrize("use_sudo", [False, True])
    def test_the_docker_runtime_is_root_inside_the_container(self, use_sudo):
        issued = self._issued({"use_sudo": use_sudo,
                               "runtime": "docker-compose",
                               "runtime_container": "c"}, euid=1000)
        assert issued == "docker exec --user root c bash -c 'iptables -S INPUT'"

    def test_the_explicit_per_command_lists_still_win(self):
        assert self._issued({"sudo_skip_commands": ["iptables"]},
                            euid=1000) == "iptables -S INPUT"
        assert self._issued({"force_sudo_commands": ["iptables"]},
                            euid=0) == "sudo iptables -S INPUT"

    def test_force_beats_skip_when_both_name_the_command(self):
        # the documented precedence: force is the stronger explicit instruction
        assert self._issued({"sudo_skip_commands": ["iptables"],
                             "force_sudo_commands": ["iptables"]},
                            euid=1000) == "sudo iptables -S INPUT"

    def test_an_unprivileged_command_still_follows_use_sudo(self):
        # the contract for everything else is untouched
        v = VirshCommand(provider_config={"use_sudo": False})
        with FakeShell() as shell, \
             patch("boxman.providers.libvirt.commands.os.geteuid",
                   return_value=1000):
            shell.on("cat")
            v.execute_shell("cat /sys/class/net/br0/flags", warn=True)
        assert shell.commands == ["cat /sys/class/net/br0/flags"]


class TestWhatBuildCommandWrites:
    """The exact strings, so the base rendering and virsh's cannot drift."""

    def test_the_base_writes_sudo_the_tool_then_arguments_then_options(self):
        tool = LibVirtCommandBase(provider_config={"use_sudo": True})
        tool.command_path = "/usr/bin/qemu-img"
        assert tool.build_command("info", "/d/a b.qcow2", output="json",
                                  force_share=True, backing=None, quiet=False) \
            == "sudo /usr/bin/qemu-img info '/d/a b.qcow2' --output=json --force-share"

    def test_the_base_without_a_tool_writes_only_what_it_is_given(self):
        assert LibVirtCommandBase().build_command("a", "b c", n=1) == "a 'b c' --n=1"

    def test_virsh_writes_its_connection_before_the_subcommand(self):
        v = VirshCommand(provider_config={
            "use_sudo": True, "virsh_cmd": "/opt/virsh",
            "uri": "qemu+ssh://u@h/system?keyfile=/k/a b"})
        assert v.build_command("snapshot-list", "vm 01", tree=True, name=None,
                               parent="s 1", roots=False) \
            == (f"{ENGLISH} sudo /opt/virsh -c "
                "'qemu+ssh://u@h/system?keyfile=/k/a b' "
                "snapshot-list 'vm 01' --tree --parent='s 1'")

    def test_virsh_writes_the_subcommand_as_it_is_given(self):
        # arguments are quoted; the subcommand never was
        assert VirshCommand().build_command("list --all", "--name") \
            == f"{ENGLISH} virsh -c qemu:///system list --all --name"

    def test_virsh_needs_a_subcommand(self):
        with pytest.raises(TypeError):
            VirshCommand().build_command()


class TestTheToolsThatConnect:
    """virt-install and virt-clone: a binary from their own config key, and
    ``--connect`` from the URI unless the caller gave one."""

    TOOLS = [(VirtInstallCommand, "virt_install_cmd", "virt-install"),
             (VirtCloneCommand, "virt_clone_cmd", "virt-clone"),
             (VirtSysprepCommand, "virt_sysprep_cmd", "virt-sysprep")]

    @pytest.mark.parametrize("tool, key, binary", TOOLS)
    def test_the_defaults(self, tool, key, binary):
        t = tool()
        assert t.command_path == binary
        assert t.uri == "qemu:///system"
        assert t.build_command() == f"{binary} --connect=qemu:///system"

    @pytest.mark.parametrize("tool, key, binary", TOOLS)
    def test_the_binary_and_the_uri_come_from_the_provider_config(
            self, tool, key, binary):
        t = tool(provider_config={key: f"/opt/{binary}", "uri": "qemu+ssh://h/s"})
        assert t.command_path == f"/opt/{binary}"
        assert t.uri == "qemu+ssh://h/s"
        assert t.build_command("x y", name="n 1") \
            == f"/opt/{binary} 'x y' --name='n 1' --connect=qemu+ssh://h/s"

    @pytest.mark.parametrize("tool, key, binary", TOOLS)
    def test_another_tools_key_is_not_read(self, tool, key, binary):
        others = {k: "/wrong" for _t, k, _b in self.TOOLS if k != key}
        assert tool(provider_config=others).command_path == binary

    @pytest.mark.parametrize("tool, key, binary", TOOLS)
    def test_a_connect_the_caller_gave_is_kept(self, tool, key, binary):
        assert tool().build_command(connect="qemu:///session", name="n") \
            == f"{binary} --connect=qemu:///session --name=n"

    @pytest.mark.parametrize("tool, key, binary", TOOLS[:2])
    def test_sudo_comes_first(self, tool, key, binary):
        t = tool(provider_config={"use_sudo": True})
        assert t.build_command(name="n") \
            == f"sudo {binary} --name=n --connect=qemu:///system"


def _unexpected_exit(code: int = 3):
    import invoke
    return invoke.exceptions.UnexpectedExit(invoke.runners.Result(
        stdout="the out", stderr="the err", exited=code, command="c"))


class TestWhatAFailedCommandSays:
    """``execute`` and ``execute_shell`` run, log and fail the same way, in
    their own words. The words are what an operator reads."""

    #: how to run "tool arg" each way, what reaches the shell, and the three
    #: wordings: the verbose line, a failed exit, a runner error
    WAYS = {
        "execute": (lambda v, **kw: v.execute("domstate", "vm01", **kw),
                    f"{ENGLISH} virsh -c qemu:///system domstate vm01",
                    "executing", "Command failed", "Error executing command"),
        "execute_shell": (lambda v, **kw: v.execute_shell("qemu-img info d", **kw),
                          "qemu-img info d",
                          "Executing shell command", "Shell command failed",
                          "Error executing shell command"),
    }

    @staticmethod
    def _virsh(**provider_config):
        v = VirshCommand(provider_config=provider_config)
        v.logger = MagicMock()
        return v

    @pytest.fixture(params=sorted(WAYS))
    def way(self, request):
        return self.WAYS[request.param]

    @staticmethod
    @contextlib.contextmanager
    def _shell(**answer):
        """A fake shell for the block, where the command of either way
        answers *answer*."""
        with FakeShell() as shell:
            shell.on("virsh", "domstate", **answer)
            shell.on("qemu-img", "info", **answer)
            yield shell

    @staticmethod
    def _asked(call) -> dict:
        """How *call* was run, as ``execute`` asked: without what
        ``utils.shell.run`` adds to every command."""
        return {key: value for key, value in call.kwargs.items()
                if key != "in_stream"}

    def test_it_is_run_hidden_and_strict_with_no_timeout(self, way):
        run_it, command, *_ = way
        v = self._virsh()
        with self._shell(stdout="ok") as shell:
            assert run_it(v).stdout == "ok"
        (call,) = shell.calls
        assert call.command == command
        assert self._asked(call) == {"hide": True, "warn": False}
        v.logger.info.assert_not_called()
        v.logger.error.assert_not_called()

    def test_hide_and_warn_reach_the_runner(self, way):
        run_it, command, *_ = way
        v = self._virsh()
        with self._shell() as shell:
            run_it(v, hide=False, warn=True)
        (call,) = shell.calls
        assert call.command == command
        assert self._asked(call) == {"hide": False, "warn": True}

    def test_verbose_announces_the_command_first(self, way):
        run_it, command, announce, _failed, _error = way
        v = self._virsh(verbose=True)
        calls = []
        v.logger.info.side_effect = lambda message: calls.append(("log", message))
        with self._shell(
                does=lambda call: calls.append(("run", call.command))):
            run_it(v)
        assert calls == [("log", f"{announce}: {command}"), ("run", command)]

    def test_a_failed_exit_is_logged_and_raised_in_these_words(self, way):
        run_it, command, _announce, failed, _error = way
        v = self._virsh()
        result = _result(stdout="the out", ok=False, stderr="the err")
        result.return_code = 7
        message = (f"{failed}: {command}\n"
                   "Exit code: 7\n"
                   "Stdout: the out\n"
                   "Stderr: the err")
        # On the function's own name, not the fake shell: a run without
        # warn=True that returns a failed result is what a mock does. The
        # real runner raises instead, and so does the fake.
        with patch(SHELL_RUN, return_value=result):
            with pytest.raises(RuntimeError) as raised:
                run_it(v)
        assert str(raised.value) == message
        assert raised.value.__cause__ is None
        v.logger.error.assert_called_once_with(message)

    def test_a_failed_exit_under_warn_is_returned_unlogged(self, way):
        run_it, *_ = way
        v = self._virsh()
        with self._shell(code=1, stderr="the err"):
            result = run_it(v, warn=True)
        assert (result.failed, result.stderr) == (True, "the err")
        v.logger.error.assert_not_called()

    def test_a_runner_error_is_logged_and_raised_in_these_words(self, way):
        run_it, command, _announce, _failed, error = way
        v = self._virsh()
        exc = _unexpected_exit(3)
        message = (f"{error}: {exc}\n"
                   f"Command: {command}\n"
                   "Exit code: 3\n"
                   "Stdout: the out\n"
                   "Stderr: the err")
        with self._shell(raises=exc):
            with pytest.raises(RuntimeError) as raised:
                run_it(v)
        assert str(raised.value) == message
        assert raised.value.__cause__ is exc
        v.logger.error.assert_called_once_with(message)

    def test_a_runner_error_under_warn_returns_its_result(self, way):
        run_it, *_ = way
        v = self._virsh()
        exc = _unexpected_exit()
        with self._shell(raises=exc):
            assert run_it(v, warn=True) is exc.result
        v.logger.error.assert_not_called()

    def test_any_other_error_of_the_runner_is_not_caught(self, way):
        run_it, *_ = way
        with self._shell(raises=OSError("no shell")):
            with pytest.raises(OSError, match="no shell"):
                run_it(self._virsh(), warn=True)

    def test_only_execute_takes_a_timeout(self):
        v = self._virsh()
        with self._shell() as shell:
            v.execute("domstate", "vm01", timeout=9)
        (call,) = shell.calls
        assert call.command == f"{ENGLISH} virsh -c qemu:///system domstate vm01"
        assert self._asked(call) == {"hide": True, "warn": False, "timeout": 9}
        with pytest.raises(TypeError):
            v.execute_shell("true", timeout=9)

    def test_a_shell_command_drops_the_reads_kept_before_it(self):
        from boxman.providers.libvirt import read_cache
        v = self._virsh()
        with FakeShell() as shell, \
             patch.object(read_cache, "through",
                          wraps=read_cache.through) as through:
            shell.on("true")
            v.execute_shell("true")
        assert [c.args[:2] for c in through.call_args_list] == [
            ("", read_cache.CHANGE)]
