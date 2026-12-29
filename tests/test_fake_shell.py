"""
The fake shell of ``tests/fakes/shell.py``: it stands where boxman starts a
process, answers by the words of a command, fails as the real runner fails,
and fails the test for a command it was given no answer for, or that its
answer refused.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import shlex
import subprocess
import sys

import invoke
import pytest

import boxman
import boxman.utils.shell as boxman_shell
import conftest
from boxman.providers.libvirt.import_image import ImageImporter
from fakes.shell import Answer, FakeShell, _parse, _unwrap
from fakes.shell_doubles import answered_by

pytest_plugins = ["pytester"]


def _aliases() -> list[tuple[str, str]]:
    """Every name a boxman module has ``run`` or ``run_stoppable`` under."""
    found = []
    for info in pkgutil.walk_packages(boxman.__path__, "boxman."):
        try:
            module = importlib.import_module(info.name)
        except Exception:
            continue
        for name, value in vars(module).items():
            if value in (boxman_shell.run, boxman_shell.run_stoppable):
                found.append((info.name, name))
    return sorted(found)


ALIASES = _aliases()


class TestWhereItStands:

    def test_boxman_has_the_shell_functions_under_many_names(self):
        """Which is why a test should not name one of them."""
        names = {name for _module, name in ALIASES}
        assert {"run", "_shell_run"} <= names
        assert len(ALIASES) >= 14

    @pytest.mark.parametrize("module, name", ALIASES,
                             ids=[f"{m}.{n}" for m, n in ALIASES])
    def test_it_answers_under_every_one_of_them(self, fake_shell, module, name):
        fake_shell.on("qemu-img", "info", stdout="{}")
        run = getattr(importlib.import_module(module), name)

        result = run("qemu-img info /images/a.qcow2", hide=True, warn=True)

        assert result.stdout == "{}"
        assert fake_shell.ran("qemu-img").argv == [
            "qemu-img", "info", "/images/a.qcow2"]

    def test_a_command_that_is_exec_ed_is_the_command(self, fake_shell):
        """``run_stoppable`` has the shell ``exec`` its program."""
        fake_shell.on("curl")
        boxman_shell.run_stoppable("curl -fsSL https://images.example/a.iso")

        call = fake_shell.ran("curl")
        assert call.wrappers == ["exec"]
        assert call.command == "exec curl -fsSL https://images.example/a.iso"
        assert call.kwargs["in_stream"] is False

    def test_it_is_gone_when_the_test_is_over(self):
        assert boxman_shell._run.__module__ == "boxman.utils.shell"
        assert subprocess.run.__module__ == "subprocess"

    def test_it_stands_in_for_a_block_of_its_own(self):
        """For a helper that has no fixture to ask for."""
        with FakeShell() as shell:
            shell.on("virsh", "list", stdout="vm01\n")
            assert boxman_shell.run("virsh list").stdout == "vm01\n"
        assert boxman_shell._run.__module__ == "boxman.utils.shell"
        assert shell.commands == ["virsh list"]

    def test_such_a_block_fails_on_leaving_for_a_swallowed_refusal(self):
        with pytest.raises(pytest.fail.Exception, match="virsh destroy vm02"):
            with FakeShell():
                try:
                    boxman_shell.run("virsh destroy vm02")
                except BaseException:
                    pass
        assert boxman_shell._run.__module__ == "boxman.utils.shell"

    def test_a_test_that_still_patches_invoke_run_keeps_its_stand_in(
            self, fake_shell, monkeypatch):
        """``run`` asks ``invoke.run`` first when it is patched; a file that
        is half moved over works."""
        monkeypatch.setattr(invoke, "run", lambda command, **kwargs: "theirs")
        assert boxman_shell.run("virsh list") == "theirs"
        assert fake_shell.calls == []


class TestAnswers:

    def test_a_command_given_an_answer_succeeds_and_prints_nothing(
            self, fake_shell):
        fake_shell.on("virt-install")
        result = boxman_shell.run("virt-install --name vm01")

        assert isinstance(result, invoke.runners.Result)
        assert (result.ok, result.failed, result.return_code) == (True, False, 0)
        assert (result.stdout, result.stderr) == ("", "")
        assert result.command == "virt-install --name vm01"

    def test_what_it_prints_and_exits_with(self, fake_shell):
        fake_shell.on("virsh", "domstate", stdout="shut off\n",
                      stderr="warning\n", code=3)
        result = boxman_shell.run("virsh domstate vm01", warn=True)

        assert (result.stdout, result.stderr) == ("shut off\n", "warning\n")
        assert (result.ok, result.failed, result.return_code) == (False, True, 3)
        assert not result

    def test_a_failure_raises_unless_it_was_run_with_warn(self, fake_shell):
        """As invoke does: code that checks ``result.failed`` after a run
        without ``warn=True`` is never reached with a failed result."""
        fake_shell.on("virsh", code=1, stderr="error: failed to connect\n")
        with pytest.raises(invoke.exceptions.UnexpectedExit) as raised:
            boxman_shell.run("virsh list", hide=True)
        assert raised.value.result.stderr == "error: failed to connect\n"

    def test_an_exception_in_place_of_an_answer(self, fake_shell):
        fake_shell.on("virt-sysprep", raises=TimeoutError("300 s"))
        with pytest.raises(TimeoutError, match="300 s"):
            boxman_shell.run("virt-sysprep -d vm01", warn=True)
        assert fake_shell.ran("virt-sysprep").argv[-1] == "vm01"

    def test_an_answer_worked_out_from_the_call(self, fake_shell):
        running = {"vm01"}

        def domstate(call):
            if call.argv[-1] in running:
                return "running\n"
            return Answer(stderr="error: no such domain\n", code=1)

        fake_shell.on("virsh", "domstate", does=domstate)
        fake_shell.on("virsh", "destroy",
                      does=lambda call: running.discard(call.argv[-1]))

        assert boxman_shell.run("virsh domstate vm01").stdout == "running\n"
        assert boxman_shell.run("virsh destroy vm01").ok
        assert boxman_shell.run("virsh domstate vm01", warn=True).failed

    def test_what_it_does_returns_an_answer_and_nothing_else(self, fake_shell):
        fake_shell.on("virsh", does=lambda call: 0)
        with pytest.raises(TypeError, match="an Answer"):
            boxman_shell.run("virsh list")

    def test_on_takes_a_program_or_a_condition(self, fake_shell):
        with pytest.raises(TypeError):
            fake_shell.on()


class TestWhichAnswer:

    def test_the_words_are_looked_for_in_order_past_the_options_between(
            self, fake_shell):
        fake_shell.on("virsh", "domstate", stdout="running\n")
        result = boxman_shell.run("virsh -c qemu:///system domstate vm01")
        assert result.stdout == "running\n"

    def test_the_program_is_matched_by_its_name_not_its_directory(
            self, fake_shell):
        fake_shell.on("virt-install")
        assert boxman_shell.run("/usr/bin/virt-install --name vm01").ok

    def test_words_in_another_order_are_another_command(self, fake_shell):
        fake_shell.on("docker", "compose", "up")
        with pytest.raises(pytest.fail.Exception):
            boxman_shell.run("docker up compose")
        fake_shell.unexpected.clear()

    def test_a_word_is_a_whole_word(self, fake_shell):
        fake_shell.on("virsh", "list")
        with pytest.raises(pytest.fail.Exception):
            boxman_shell.run("virsh snapshot-list vm01")
        fake_shell.unexpected.clear()

    def test_the_answer_given_with_more_words_wins(self, fake_shell):
        fake_shell.on("virsh", "domstate", stdout="specific\n")
        fake_shell.on("virsh", stdout="general\n")
        assert boxman_shell.run("virsh domstate vm01").stdout == "specific\n"
        assert boxman_shell.run("virsh list").stdout == "general\n"

    def test_of_two_as_specific_the_one_given_last_wins(self, fake_shell):
        fake_shell.on("virsh", "domstate", stdout="the file's default\n")
        fake_shell.on("virsh", "domstate", stdout="this test's\n")
        assert boxman_shell.run("virsh domstate vm01").stdout == "this test's\n"

    def test_a_condition_narrows_an_answer(self, fake_shell):
        fake_shell.on("virsh", "domstate", stdout="running\n")
        fake_shell.on("virsh", "domstate", stdout="shut off\n",
                      when=lambda call: call.argv[-1] == "vm02")
        assert boxman_shell.run("virsh domstate vm01").stdout == "running\n"
        assert boxman_shell.run("virsh domstate vm02").stdout == "shut off\n"

    def test_a_condition_alone_is_for_any_program(self, fake_shell):
        fake_shell.on(when=lambda call: "BOXMAN_PROBE" in call.command,
                      stdout="BOXMAN_PROBE=2\n")
        result = boxman_shell.run("n=$(pgrep -c qemu); echo BOXMAN_PROBE=$n")
        assert result.stdout == "BOXMAN_PROBE=2\n"

    def test_an_answer_given_for_a_block_is_withdrawn_after_it(
            self, fake_shell):
        fake_shell.on("docker", "ps", stdout="running\n")
        with fake_shell.on("docker", "ps", stdout="exited\n"):
            assert boxman_shell.run("docker ps -a").stdout == "exited\n"
        assert boxman_shell.run("docker ps -a").stdout == "running\n"


class TestWhatWrapsACommand:

    @pytest.mark.parametrize("command, wrappers", [
        ("virsh list --all", []),
        ("sudo virsh list --all", ["sudo"]),
        ("sudo -n virsh list --all", ["sudo"]),
        ("sudo -u libvirt-qemu -n virsh list --all", ["sudo"]),
        ("exec virsh list --all", ["exec"]),
        ("sh -c 'virsh list --all'", ["sh -c"]),
        ("docker exec --user root boxman-libvirt bash -c 'virsh list --all'",
         ["docker exec boxman-libvirt", "bash -c"]),
        ("docker exec --user root -e TOKEN boxman-libvirt virsh list --all",
         ["docker exec boxman-libvirt"]),
        ("docker exec -i c1 bash -c 'sudo -n virsh list --all'",
         ["docker exec c1", "bash -c", "sudo"]),
        ("LC_ALL=C.UTF-8 LANGUAGE= virsh list --all",
         ["LC_ALL=C.UTF-8", "LANGUAGE="]),
        ("LC_ALL=C.UTF-8 LANGUAGE= sudo virsh list --all",
         ["LC_ALL=C.UTF-8", "LANGUAGE=", "sudo"]),
        ("docker exec --user root c1 bash -c 'LC_ALL=C virsh list --all'",
         ["docker exec c1", "bash -c", "LC_ALL=C"]),
    ])
    def test_is_taken_off_and_kept(self, fake_shell, command, wrappers):
        fake_shell.on("virsh", "list", stdout="vm01\n")
        assert boxman_shell.run(command).stdout == "vm01\n"

        call = fake_shell.ran("virsh")
        assert call.argv == ["virsh", "list", "--all"]
        assert call.wrappers == wrappers
        assert call.command == command
        assert call.sudo is ("sudo" in wrappers)

    def test_what_the_shell_sets_for_the_command_is_on_the_call(
            self, fake_shell):
        fake_shell.on("virsh", "list")
        boxman_shell.run("LC_ALL=C.UTF-8 LANGUAGE= sudo virsh list")
        assert fake_shell.ran("virsh").assigned == {"LC_ALL": "C.UTF-8",
                                                    "LANGUAGE": ""}
        boxman_shell.run("sudo virsh list")
        assert fake_shell.runs("virsh")[-1].assigned == {}

    def test_the_container_is_on_the_call(self, fake_shell):
        fake_shell.on("test")
        boxman_shell.run("docker exec --user root lab-libvirt test -d '/a b'")

        call = fake_shell.ran("test")
        assert call.container == "lab-libvirt"
        assert call.argv == ["test", "-d", "/a b"]
        assert fake_shell.ran("test", when=lambda c: not c.sudo) is call

    def test_a_command_in_no_container_has_none(self, fake_shell):
        fake_shell.on("virsh")
        boxman_shell.run("virsh list")
        assert fake_shell.ran("virsh").container is None

    @pytest.mark.parametrize("argv", [
        ["sudo"], ["exec"], ["sudo", "-n"], ["docker", "exec", "c1"],
        ["docker", "ps", "-a"], ["sh", "-c", ""], ["sh", "-c", "it's"],
        ["sh", "script.sh"], ["LC_ALL=C"], ["--opt=a", "virsh"],
        ["1A=b", "virsh"]])
    def test_what_only_looks_like_a_wrapper_is_left_as_it_is(self, argv):
        assert _unwrap(argv) == (argv, [])

    def test_a_command_whose_quotes_do_not_close_is_split_on_spaces(
            self, fake_shell):
        fake_shell.on("echo")
        boxman_shell.run("echo it's")
        assert fake_shell.ran("echo").argv == ["echo", "it's"]


class TestALineOfSeveralCommands:
    """boxman's commands are often short shell lines: a guard and then the
    command, a command and where its output goes."""

    #: how ``disk.create_image_exclusive`` has ``qemu-img`` make an image
    BOOT_DISK = ('cd -P -- /w/.boxman-new.7.ab12.vm01.qcow2 && '
                 '[ "$(stat -c %d:%i .)" = 66306:99 ] || exit 97; '
                 'sudo qemu-img create -f qcow2 "/proc/$$/cwd/image" 20G')

    def test_an_answer_is_for_a_line_with_its_command_anywhere_in_it(
            self, fake_shell):
        fake_shell.on("qemu-img", "create")
        assert boxman_shell.run(self.BOOT_DISK, hide=True, warn=True).ok

        call = fake_shell.ran("qemu-img", "create")
        assert call.command == self.BOOT_DISK
        # the command the answer was for, and the rest of the line
        assert call.argv == ["qemu-img", "create", "-f", "qcow2",
                             "/proc/$$/cwd/image", "20G"]
        assert call.program == "qemu-img"
        assert [argv[0] for argv in call.simple] == [
            "cd", "[", "exit", "qemu-img"]
        assert call.simple[2] == ["exit", "97"]
        assert call.sudo is True

    def test_the_line_is_run_and_kept_once(self, fake_shell):
        fake_shell.on("qemu-img", "create")
        fake_shell.on("cd")
        boxman_shell.run(self.BOOT_DISK)
        assert len(fake_shell.calls) == 1
        # of two answers as specific, the more specific one is still used
        assert fake_shell.calls[0].program == "qemu-img"
        assert fake_shell.runs("cd") == fake_shell.runs("qemu-img")

    def test_until_it_is_answered_a_call_is_its_first_command(self, fake_shell):
        with pytest.raises(pytest.fail.Exception, match="qemu-img create"):
            boxman_shell.run(self.BOOT_DISK)
        (call,) = fake_shell.unexpected
        assert call.program == "cd"
        fake_shell.unexpected.clear()

    def test_a_condition_is_asked_about_the_command_the_words_are(
            self, fake_shell):
        """Not about the first command of the line: an answer for
        ``qemu-img create`` of 20G is for a line that gets to it through a
        ``cd``."""
        fake_shell.on("qemu-img", "create")
        fake_shell.on("qemu-img", "create", stderr="no space left", code=1,
                      when=lambda call: call.argv[-1] == "20G")

        result = boxman_shell.run(
            "cd /tmp; qemu-img create -f qcow2 d.qcow2 20G", warn=True)
        assert (result.failed, result.stderr) == (True, "no space left")
        assert boxman_shell.run(self.BOOT_DISK, warn=True).failed

        other = boxman_shell.run(
            "cd /tmp; qemu-img create -f qcow2 d.qcow2 10G", warn=True)
        assert other.ok

    def test_a_condition_picks_among_the_commands_that_are_the_words(
            self, fake_shell):
        asked = []

        def of_the_second_disk(call):
            asked.append(list(call.argv))
            return call.argv[-2] == "b.qcow2"

        fake_shell.on("qemu-img", "create", stdout="made b\n",
                      when=of_the_second_disk)
        line = ("qemu-img create a.qcow2 1G && sudo qemu-img create b.qcow2 2G"
                " && qemu-img info b.qcow2")
        assert boxman_shell.run(line).stdout == "made b\n"

        # asked about each `qemu-img create` in turn, and about no other
        assert asked[:2] == [["qemu-img", "create", "a.qcow2", "1G"],
                             ["qemu-img", "create", "b.qcow2", "2G"]]
        assert ["qemu-img", "info", "b.qcow2"] not in asked
        assert fake_shell.ran("qemu-img", "create").argv == [
            "qemu-img", "create", "b.qcow2", "2G"]

    def test_a_condition_with_no_words_is_asked_about_every_command(
            self, fake_shell):
        fake_shell.on(when=lambda call: call.program == "qemu-img",
                      stdout="made\n")
        assert boxman_shell.run(self.BOOT_DISK).stdout == "made\n"

        call = fake_shell.ran(when=lambda call: call.program == "qemu-img")
        assert call.program == "qemu-img"
        assert call.argv[-1] == "20G"

    def test_a_condition_that_is_true_of_no_command_is_no_answer(
            self, fake_shell):
        fake_shell.on("qemu-img", "create",
                      when=lambda call: call.argv[-1] == "99G")
        with pytest.raises(pytest.fail.Exception, match="qemu-img create"):
            boxman_shell.run(self.BOOT_DISK)

        # and the call is left as it was: its first command
        (call,) = fake_shell.unexpected
        assert call.program == "cd"
        fake_shell.unexpected.clear()

    def test_a_condition_sees_the_whole_line_too(self, fake_shell):
        fake_shell.on("qemu-img", "create", stdout="guarded\n",
                      when=lambda call: ["exit", "97"] in call.simple
                      and call.sudo)
        assert boxman_shell.run(self.BOOT_DISK).stdout == "guarded\n"

    def test_a_line_with_no_command_in_it_can_be_answered_by_a_condition(
            self, fake_shell):
        fake_shell.on(when=lambda call: call.command == ";", stdout="nothing\n")
        assert boxman_shell.run(";").stdout == "nothing\n"
        assert fake_shell.calls[0].argv == []

    def test_a_redirection_is_words_of_its_command(self, fake_shell):
        fake_shell.on("docker", "cp")
        boxman_shell.run("docker cp c1:/etc/libvirt - > '/tmp/a b/etc.tar'")
        assert fake_shell.ran("docker", "cp").argv[-2:] == [
            ">", "/tmp/a b/etc.tar"]

    def test_a_script_given_to_a_shell_is_its_commands(self, fake_shell):
        fake_shell.on("test", "-d")
        boxman_shell.run("docker exec --user root c1 bash -c "
                         "'test -d /x && echo yes || echo no'")

        call = fake_shell.ran("test")
        assert call.simple == [["test", "-d", "/x"], ["echo", "yes"],
                               ["echo", "no"]]
        assert call.wrappers == ["docker exec c1", "bash -c"]

    @pytest.mark.parametrize("words, commands", [
        (["virsh", "list"], [["virsh", "list"]]),
        (["a", "&&", "b", "||", "c", ";", "d", "|", "e"],
         [["a"], ["b"], ["c"], ["d"], ["e"]]),
        (["exit", "97;", "qemu-img", "create"],
         [["exit", "97"], ["qemu-img", "create"]]),
        (["virt-install", "--os-variant=win2k22; true"],
         [["virt-install", "--os-variant=win2k22; true"]]),
        (["sudo", "-n", "virsh", "list", "&&", "sudo", "virsh", "start", "vm"],
         [["virsh", "list"], ["virsh", "start", "vm"]]),
        ([";"], []),
        ([], []),
    ])
    def test_the_commands_of_a_line(self, words, commands):
        assert _parse(words)[0] == commands


class TestWhatWasRun:

    def test_every_call_is_kept_in_order_with_how_it_was_run(self, fake_shell):
        fake_shell.on("qemu-img")
        fake_shell.on("virt-install")
        boxman_shell.run("qemu-img create -f qcow2 a.qcow2 20G", hide=True,
                         warn=True)
        boxman_shell.run("virt-install --name vm01", env={"LANG": "C"})

        assert fake_shell.commands == [
            "qemu-img create -f qcow2 a.qcow2 20G", "virt-install --name vm01"]
        first, second = fake_shell.calls
        assert (first.program, first.via) == ("qemu-img", "shell")
        assert first.kwargs == {"hide": True, "warn": True, "in_stream": False}
        assert second.kwargs["env"] == {"LANG": "C"}
        assert str(second) == "virt-install --name vm01"

    def test_runs_are_the_calls_of_a_command(self, fake_shell):
        fake_shell.on("virsh")
        for command in ("virsh domstate vm01", "virsh list", "virsh domstate vm02"):
            boxman_shell.run(command)

        assert [call.argv[-1] for call in fake_shell.runs("virsh", "domstate")
                ] == ["vm01", "vm02"]
        assert fake_shell.runs("qemu-img") == []

    def test_ran_is_the_one_call_and_says_so_when_it_is_not(self, fake_shell):
        fake_shell.on("virsh")
        boxman_shell.run("virsh domstate vm01")
        boxman_shell.run("virsh domstate vm02")

        assert fake_shell.ran("virsh", "domstate", "vm02").argv[-1] == "vm02"
        with pytest.raises(AssertionError, match="2 commands were virsh"):
            fake_shell.ran("virsh")
        with pytest.raises(AssertionError,
                           match="(?s)0 commands were qemu-img.*virsh domstate vm01"):
            fake_shell.ran("qemu-img")


def _as_boxman(source: str, **names):
    """Run *source* as a module of boxman would."""
    scope = {"__name__": "boxman.providers.libvirt.somewhere",
             "subprocess": subprocess, **names}
    exec(source, scope)
    return scope


class TestSubprocessRun:
    """The other place boxman starts a process from."""

    def test_a_call_from_boxman_is_answered_and_kept(self, fake_shell):
        fake_shell.on("skopeo", "inspect", stdout='{"Digest": "sha256:1"}')
        scope = _as_boxman(
            "done = subprocess.run(['skopeo', 'inspect', 'docker://r/i'],"
            " capture_output=True, text=True, timeout=30)")

        done = scope["done"]
        assert isinstance(done, subprocess.CompletedProcess)
        assert (done.returncode, done.stdout, done.stderr) == (
            0, '{"Digest": "sha256:1"}', "")
        assert done.args == ["skopeo", "inspect", "docker://r/i"]
        call = fake_shell.ran("skopeo")
        assert (call.via, call.command) == (
            "subprocess", "skopeo inspect docker://r/i")
        assert call.kwargs["timeout"] == 30

    def test_a_call_from_anything_else_is_really_run(self, fake_shell):
        """pytest, the test itself, a library: none of boxman's business."""
        done = subprocess.run(
            [sys.executable, "-c", "print('really ran')"],
            capture_output=True, text=True, check=True)
        assert done.stdout == "really ran\n"
        assert fake_shell.calls == []

    def test_check_output_from_boxman_goes_through_it_too(self, fake_shell):
        fake_shell.on("uname", stdout="Linux\n")
        scope = _as_boxman("out = subprocess.check_output(['uname'], text=True)")
        assert scope["out"] == "Linux\n"

    @pytest.mark.parametrize("how, stdout, stderr", [
        ("capture_output=True, text=True", "out", "err"),
        ("capture_output=True", b"out", b"err"),
        ("stdout=subprocess.PIPE, encoding='utf-8'", "out", None),
        ("", None, None),
    ], ids=["text", "bytes", "stdout-only", "not-captured"])
    def test_output_is_what_the_call_asked_to_capture(
            self, fake_shell, how, stdout, stderr):
        fake_shell.on("oras", stdout="out", stderr="err")
        done = _as_boxman(f"done = subprocess.run(['oras', 'pull'], {how})")["done"]
        assert (done.stdout, done.stderr) == (stdout, stderr)

    def test_a_shell_command_line_is_split_into_its_words(self, fake_shell):
        fake_shell.on("ansible-playbook")
        _as_boxman("subprocess.run('sudo -n ansible-playbook site.yml',"
                   " shell=True, cwd='/work')")

        call = fake_shell.ran("ansible-playbook")
        assert (call.argv, call.sudo) == (["ansible-playbook", "site.yml"], True)
        assert call.kwargs == {"shell": True, "cwd": "/work"}

    def test_a_string_with_no_shell_is_the_name_of_one_program(
            self, fake_shell):
        """As ``subprocess`` takes it, blanks and all: an answer for ``ssh``
        is not for it, and the test is told what it is looking at."""
        fake_shell.on("ssh")
        with pytest.raises(pytest.fail.Exception) as raised:
            _as_boxman("subprocess.run('ssh -F cfg vm01')")

        message = str(raised.value)
        assert ("    ssh -F cfg vm01\n"
                "        (one string and no shell=True: subprocess takes all "
                "of it for the program's name)") in message
        (call,) = fake_shell.unexpected
        assert (call.command, call.argv) == (
            "ssh -F cfg vm01", ["ssh -F cfg vm01"])
        fake_shell.unexpected.clear()

    def test_a_list_under_shell_true_is_its_first_item(self, fake_shell):
        """The shell is given the first for its command line; the others
        are its own arguments, and no words of the command."""
        fake_shell.on("ssh")
        _as_boxman("subprocess.run(['ssh', '-F', 'cfg', 'vm01'], shell=True)")
        call = fake_shell.ran("ssh")
        assert (call.command, call.argv) == ("ssh", ["ssh"])

        fake_shell.on("ansible")
        _as_boxman("subprocess.run(['sudo ansible all -m ping'], shell=True)")
        call = fake_shell.ran("ansible")
        assert (call.argv, call.sudo) == (["ansible", "all", "-m", "ping"], True)

    def test_a_failure_is_returned_unless_it_was_run_with_check(
            self, fake_shell):
        fake_shell.on("skopeo", code=2, stderr="unauthorized\n")
        done = _as_boxman("done = subprocess.run(['skopeo', 'copy'],"
                          " capture_output=True, text=True)")["done"]
        assert (done.returncode, done.stderr) == (2, "unauthorized\n")

        with pytest.raises(subprocess.CalledProcessError) as raised:
            _as_boxman("subprocess.run(['skopeo', 'copy'], check=True,"
                       " capture_output=True, text=True)")
        assert (raised.value.returncode, raised.value.stderr) == (
            2, "unauthorized\n")

    def test_a_program_that_is_not_installed(self, fake_shell):
        fake_shell.on("oras", raises=FileNotFoundError(2, "No such file", "oras"))
        with pytest.raises(FileNotFoundError):
            _as_boxman("subprocess.run(['oras', 'version'])")

    def test_a_command_with_no_answer_fails_there_too(self, fake_shell):
        with pytest.raises(pytest.fail.Exception, match="skopeo login"):
            _as_boxman("subprocess.run(['skopeo', 'login', 'r.example'])")
        fake_shell.unexpected.clear()


#: A program that prints the bytes it is given in hex, the first on stdout
#: and the second on stderr, each in one write, and exits with the third.
_PRINTS = ("import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1])); "
           "sys.stderr.buffer.write(bytes.fromhex(sys.argv[2])); "
           "raise SystemExit(int(sys.argv[3]))")
#: its name, as the fake shell is told of it
_PRINTER = os.path.basename(sys.executable)


def _printing(out: bytes, err: bytes, code: int = 0) -> list[str]:
    return [sys.executable, "-c", _PRINTS, out.hex(), err.hex(), str(code)]


def _with_on(shell, out, err, code):
    shell.on(_PRINTER, stdout=out, stderr=err, code=code)


def _with_does(shell, out, err, code):
    shell.on(_PRINTER, does=lambda call: Answer(out, err, code))


def _with_a_double(shell, out, err, code):
    answered_by(
        shell,
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, out, err),
        _PRINTER, argv=True)


#: every way a test says what a command printed
GIVEN = {"on()": _with_on, "does=": _with_does, "a double": _with_a_double}

PRINTED = {
    "ascii": b"plain\n",
    "utf-8": "h\u00e9llo \u2713\n".encode(),
    "invalid-with-a-nul": b"\xff\x00\x89PNG",
    "newlines": b"a\r\nb\rc\n",
    "cut-short": b"ok \xe2\x82",
}
#: for invoke, which decodes each read of a thousand bytes on its own
PRINTED_AT_LENGTH = {
    **PRINTED,
    "shared-by-two-reads": b"a" * 999 + "\u00e9".encode() + b"z",
    "within-the-third-read": b"x" * 2500 + "\u00e9".encode(),
}
SUBPROCESS_CALLS = {
    "bytes": {"capture_output": True},
    "text": {"capture_output": True, "text": True},
    "universal-newlines": {"capture_output": True, "universal_newlines": True},
    "utf-8": {"capture_output": True, "encoding": "utf-8"},
    "utf-8-replace": {"capture_output": True, "encoding": "utf-8",
                      "errors": "replace"},
    "errors-alone": {"capture_output": True, "errors": "replace"},
    "latin-1": {"capture_output": True, "encoding": "latin-1"},
    "stdout-alone": {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL,
                     "encoding": "utf-8"},
}
RUNNER_CALLS = {"locale": {}, "latin-1": {"encoding": "latin-1"}}


def _came_to(call):
    """What *call* came to: what it handed back of each stream, or what it
    raised over them."""
    try:
        done = call()
    except UnicodeDecodeError as error:
        return ("raised", type(error).__name__, error.args)
    except subprocess.CalledProcessError as error:
        return ("raised", type(error).__name__, error.returncode,
                error.stdout, error.stderr)
    return ("returned", done.stdout, done.stderr)


def _subprocess_run_from_boxman(argv, how):
    return _as_boxman("done = subprocess.run(argv, **how)",
                      argv=argv, how=how)["done"]


class TestBytesACommandPrints:
    """
    Given as bytes, what a command prints comes back as the real call hands
    it back. Each case is run for real, by a program that prints the bytes,
    and through the fake shell, and what the two came to is compared.

    Not matched, since the fake shell has no program to read from:

    * A program that prints in pieces. invoke's reads then end where the
      pieces do, and a character is replaced only where two reads share it.
      The fake shell has the reads of a program that prints all at once.
    * ``pty=True``. The terminal makes each ``\\n`` a ``\\r\\n`` and gives
      stderr as stdout. The fake shell does neither, for text or for bytes.
    * Text given as an answer. A text call reads it as it is, with no
      newline translated.
    """

    @pytest.mark.parametrize("how", SUBPROCESS_CALLS.values(),
                             ids=list(SUBPROCESS_CALLS))
    @pytest.mark.parametrize("printed", PRINTED.values(), ids=list(PRINTED))
    def test_subprocess_run_hands_them_back_as_the_real_one(
            self, printed, how):
        """Unchanged, unless the call asked for text: then decoded as it
        says, or raised over, and every newline made ``\\n``."""
        argv = _printing(printed, printed)
        real = _came_to(lambda: subprocess.run(argv, **how))

        for given, give in GIVEN.items():
            with FakeShell() as shell:
                give(shell, printed, printed, 0)
                fake = _came_to(lambda: _subprocess_run_from_boxman(argv, how))
            assert fake == real, f"given with {given}"

    def test_bytes_on_stderr_that_do_not_decode_raise_too(self):
        argv = _printing(b"fine\n", b"\xff")
        how = {"capture_output": True, "encoding": "utf-8"}
        real = _came_to(lambda: subprocess.run(argv, **how))

        with FakeShell() as shell:
            shell.on(_PRINTER, stdout=b"fine\n", stderr=b"\xff")
            fake = _came_to(lambda: _subprocess_run_from_boxman(argv, how))

        assert fake == real == (
            "raised", "UnicodeDecodeError",
            ("utf-8", b"\xff", 0, 1, "invalid start byte"))

    def test_what_a_call_did_not_capture_is_not_decoded(self):
        argv = _printing(b"\xff", b"\xff")
        how = {"text": True, "stdout": subprocess.DEVNULL,
               "stderr": subprocess.DEVNULL}
        real = _came_to(lambda: subprocess.run(argv, **how))

        with FakeShell() as shell:
            shell.on(_PRINTER, stdout=b"\xff", stderr=b"\xff")
            fake = _came_to(lambda: _subprocess_run_from_boxman(argv, how))

        assert fake == real == ("returned", None, None)

    @pytest.mark.parametrize("how", [
        {"capture_output": True},
        {"capture_output": True, "encoding": "utf-8", "errors": "replace"},
    ], ids=["bytes", "utf-8-replace"])
    def test_a_command_that_failed_under_check_carries_them(self, how):
        printed = PRINTED["invalid-with-a-nul"]
        argv = _printing(printed, printed, 3)
        how = {**how, "check": True}
        real = _came_to(lambda: subprocess.run(argv, **how))
        assert real[:3] == ("raised", "CalledProcessError", 3)

        for given, give in GIVEN.items():
            with FakeShell() as shell:
                give(shell, printed, printed, 3)
                fake = _came_to(lambda: _subprocess_run_from_boxman(argv, how))
            assert fake == real, f"given with {given}"

    def test_bytes_out_of_does_are_what_the_command_printed(self, fake_shell):
        fake_shell.on("oras", does=lambda call: b"\xff\x00")
        done = _subprocess_run_from_boxman(
            ["oras", "blob", "fetch"], {"capture_output": True})
        assert (done.stdout, done.stderr) == (b"\xff\x00", b"")

    @pytest.mark.parametrize("how", RUNNER_CALLS.values(),
                             ids=list(RUNNER_CALLS))
    @pytest.mark.parametrize("printed", PRINTED_AT_LENGTH.values(),
                             ids=list(PRINTED_AT_LENGTH))
    def test_boxmans_runner_hands_them_back_as_invoke_does(
            self, printed, how):
        """Always text: each read decoded on its own, what does not decode
        replaced, and no newline translated."""
        command = shlex.join(_printing(printed, printed))
        real = boxman_shell.run(command, hide=True, warn=True, **how)

        for given, give in GIVEN.items():
            with FakeShell() as shell:
                give(shell, printed, printed, 0)
                fake = boxman_shell.run(command, hide=True, warn=True, **how)
            assert (fake.stdout, fake.stderr) == (real.stdout, real.stderr), (
                f"given with {given}")

    def test_what_is_not_bytes_is_handed_back_as_it_was_given(
            self, fake_shell):
        """Text, with its newlines as they are; and the ``None`` of a test
        whose command gave no output at all, which boxman has to read too
        (``test_domain_absence_checks.py``)."""
        fake_shell.on("virsh", "list", stdout=None, stderr="warned\r\n")
        got = boxman_shell.run("virsh list --all --name", hide=True)
        assert (got.stdout, got.stderr) == (None, "warned\r\n")

        fake_shell.on("oras", stdout="a\r\nb\n", stderr=None)
        done = _subprocess_run_from_boxman(
            ["oras", "pull"], {"capture_output": True, "text": True})
        assert (done.stdout, done.stderr) == ("a\r\nb\n", None)

    def test_a_character_two_reads_share_is_replaced_as_invoke_does(
            self, fake_shell):
        """What the comparison above shows for the real runner, said once
        in so many words."""
        fake_shell.on("virsh", stdout=b"a" * 999 + "\u00e9".encode() + b"z")
        got = boxman_shell.run("virsh dumpxml vm01", hide=True,
                               encoding="utf-8")
        assert got.stdout == "a" * 999 + "\ufffd\ufffd" + "z"


class TestACommandWithNoAnswer:

    def test_fails_at_once_and_names_it(self, fake_shell):
        fake_shell.on("qemu-img", "create")
        with pytest.raises(pytest.fail.Exception) as raised:
            boxman_shell.run("sudo virt-install --name vm01 --memory 2048",
                             hide=True, warn=True)

        message = str(raised.value)
        assert "sudo virt-install --name vm01 --memory 2048" in message
        assert "[in: sudo]" in message
        assert "Answers were given for: qemu-img create." in message
        assert "It was not run" in message
        (call,) = fake_shell.unexpected
        assert call.program == "virt-install"
        assert fake_shell.calls == [call]
        fake_shell.unexpected.clear()

    def test_is_not_a_failure_that_code_catching_exception_swallows(
            self, fake_shell):
        try:
            boxman_shell.run("virsh list")
        except Exception:
            pytest.fail("the refusal was caught as an ordinary exception")
        except BaseException:
            pass
        fake_shell.unexpected.clear()

    def test_verify_fails_for_one_that_was_swallowed(self):
        shell = FakeShell()
        try:
            shell._shell_run("virsh undefine vm01")
        except BaseException:
            pass
        with pytest.raises(pytest.fail.Exception, match="virsh undefine vm01"):
            shell.verify()

    def test_verify_passes_when_every_command_had_an_answer(self):
        shell = FakeShell()
        shell.on("virsh")
        shell._shell_run("virsh list")
        shell.verify()

    _SESSION = """
import boxman.utils.shell as boxman_shell


def test_with_an_answer_for_everything(fake_shell):
    fake_shell.on("virsh", "list")
    boxman_shell.run("virsh list")


def test_a_command_with_no_answer(fake_shell):
    boxman_shell.run("virsh undefine vm01")


def test_one_that_the_code_swallowed(fake_shell):
    try:
        boxman_shell.run("virsh destroy vm02")
    except BaseException:
        pass


def test_without_the_fixture_nothing_is_stood_in_for():
    assert boxman_shell._run.__module__ == "boxman.utils.shell"
"""

    def test_fails_the_test_once_whether_or_not_the_failure_reached_it(
            self, pytester):
        pytester.makepyfile(self._SESSION)
        result = pytester.runpytest_inprocess("-p", "no:randomly",
                                              plugins=[conftest])

        # pytest counts the one that was swallowed as a pass of its call
        # and an error of its teardown: the run fails either way
        result.assert_outcomes(passed=3, failed=1, errors=1)
        assert result.ret == pytest.ExitCode.TESTS_FAILED
        text = result.stdout.str()
        assert "    virsh undefine vm01" in text
        assert "    virsh destroy vm02" in text
        # the one that reached the test fails it, and is not reported a
        # second time when the test ends
        assert "ERROR at teardown of test_a_command_with_no_answer" not in text
        assert "ERROR at teardown of test_one_that_the_code_swallowed" in text


def _must_not_run(call):
    raise AssertionError(f"must not be run here: {call.command}")


def _importer() -> ImageImporter:
    """An importer with only what ``check_vm_exists`` reads. It catches
    ``Exception`` around the command it runs, and answers False."""
    importer = ImageImporter.__new__(ImageImporter)
    importer.uri = "qemu:///system"
    importer._log_warning = lambda message: None
    return importer


class TestAnAnswerThatRefuses:
    """An answer that raises an ``AssertionError``, or calls ``pytest.fail``,
    is the test refusing the command. Code that catches ``Exception``
    swallows an ``AssertionError``, so the refusal is kept as a command with
    no answer is, and fails the test when it ends."""

    @pytest.mark.parametrize("answer, kind, why", [
        ({"does": _must_not_run}, AssertionError,
         "AssertionError: must not be run here: sudo virsh destroy vm01"),
        ({"raises": AssertionError("must not be run here")}, AssertionError,
         "AssertionError: must not be run here"),
        ({"raises": AssertionError}, AssertionError, "AssertionError"),
        ({"does": lambda call: pytest.fail("must not be run here")},
         pytest.fail.Exception, "Failed: must not be run here"),
    ], ids=["does-asserts", "raises-an-assertion", "raises-the-class",
            "does-calls-pytest-fail"])
    def test_it_is_raised_where_the_command_was_run_and_kept(
            self, fake_shell, answer, kind, why):
        fake_shell.on("virsh", "destroy", **answer)
        with pytest.raises(kind):
            boxman_shell.run("sudo virsh destroy vm01", warn=True)

        (call,) = fake_shell.unexpected
        assert (call.program, call.sudo) == ("virsh", True)
        assert isinstance(call.refused, kind)
        assert fake_shell.calls == [call]

        with pytest.raises(pytest.fail.Exception) as raised:
            fake_shell.verify()
        message = str(raised.value)
        assert "this test's own answer for it refused" in message
        assert ("    sudo virsh destroy vm01   [in: sudo]\n"
                f"        {why}") in message
        assert "gave no answer for" not in message
        fake_shell.unexpected.clear()

    def test_code_that_catches_exception_does_not_hide_it(self):
        """``check_vm_exists`` answers False for a ``virsh list`` that was
        refused, as it does for one that failed. The block still fails."""
        with pytest.raises(pytest.fail.Exception,
                           match="must not be run here: LC_ALL=C.UTF-8 "
                                 "LANGUAGE= virsh -c"):
            with FakeShell() as shell:
                shell.on("virsh", "list", does=_must_not_run)
                assert _importer().check_vm_exists("vm1") is False
        assert [call.program for call in shell.unexpected] == ["virsh"]

    @pytest.mark.parametrize("how", ["raises", "does"])
    @pytest.mark.parametrize("raised", [
        OSError(2, "No such file or directory", "virsh"),
        PermissionError(13, "Permission denied"),
        RuntimeError("the runner broke"),
        subprocess.TimeoutExpired("virsh list", 5),
        KeyError("vm01"),
    ], ids=lambda raised: type(raised).__name__)
    def test_any_other_exception_is_what_running_the_command_raised(
            self, fake_shell, raised, how):
        """A program that is not there, a timeout, a runner that broke: the
        test is saying what happened, not that the command must not run."""
        def does(call):
            raise raised

        fake_shell.on("virsh", "list",
                      **({"raises": raised} if how == "raises"
                         else {"does": does}))
        with pytest.raises(type(raised)) as got:
            boxman_shell.run("virsh list", warn=True)

        assert got.value is raised
        assert fake_shell.unexpected == []
        fake_shell.verify()

    def test_a_command_that_cannot_be_run_fails_no_test_that_handles_it(
            self, fake_shell):
        """The same ``check_vm_exists``, the same False, and nothing kept."""
        fake_shell.on("virsh", "list",
                      raises=OSError(2, "No such file or directory", "virsh"))
        assert _importer().check_vm_exists("vm1") is False
        assert fake_shell.unexpected == []

    def test_it_is_one_through_subprocess_run_too(self, fake_shell):
        fake_shell.on("skopeo", "login", does=_must_not_run)
        with pytest.raises(AssertionError, match="must not be run here"):
            _as_boxman("subprocess.run(['skopeo', 'login', 'r.example'])")

        (call,) = fake_shell.unexpected
        assert (call.via, type(call.refused)) == ("subprocess", AssertionError)
        fake_shell.unexpected.clear()

    def test_verify_says_which_were_refused_and_which_had_no_answer(self):
        shell = FakeShell()
        shell.on("virsh", "destroy", does=_must_not_run)
        for command in ("virsh destroy vm01", "virsh undefine vm01"):
            try:
                shell._shell_run(command)
            except BaseException:
                pass
        assert [call.refused is None for call in shell.unexpected] == [
            False, True]

        with pytest.raises(pytest.fail.Exception) as raised:
            shell.verify()
        no_answer, refused = str(raised.value).split("\n\n")
        assert "gave no answer for" in no_answer
        assert "    virsh undefine vm01\n" in no_answer
        assert "vm01" not in no_answer.replace("virsh undefine vm01", "")
        assert "this test's own answer for it refused" in refused
        assert refused.endswith(
            "    virsh destroy vm01\n"
            "        AssertionError: must not be run here: virsh destroy vm01")

    _SESSION = """
import boxman.utils.shell as boxman_shell


def must_not_run(call):
    raise AssertionError(f"must not be run here: {call.command}")


def test_a_refusal_that_reaches_the_test(fake_shell):
    fake_shell.on("virsh", "destroy", does=must_not_run)
    boxman_shell.run("virsh destroy vm01")


def test_one_that_the_code_swallowed(fake_shell):
    fake_shell.on("virsh", "destroy", does=must_not_run)
    try:
        boxman_shell.run("virsh destroy vm02")
    except Exception:
        pass


def test_a_command_that_cannot_be_run_and_is_handled(fake_shell):
    fake_shell.on("virsh", "destroy", raises=OSError(2, "No such file"))
    try:
        boxman_shell.run("virsh destroy vm03")
    except Exception:
        pass
"""

    def test_it_fails_the_test_once_whether_or_not_it_reached_the_test(
            self, pytester):
        pytester.makepyfile(self._SESSION)
        result = pytester.runpytest_inprocess("-p", "no:randomly",
                                              plugins=[conftest])

        # as for a command with no answer: the one that was swallowed is a
        # pass of its call and an error of its teardown
        result.assert_outcomes(passed=2, failed=1, errors=1)
        text = result.stdout.str()
        assert "ERROR at teardown of test_a_refusal_that_reaches_the_test" not in text
        assert "ERROR at teardown of test_one_that_the_code_swallowed" in text
        assert ("    virsh destroy vm02\n"
                "        AssertionError: must not be run here: "
                "virsh destroy vm02") in text
        assert "vm03" not in text
