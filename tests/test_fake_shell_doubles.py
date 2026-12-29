"""
``fakes.shell_doubles``: a test's own double for a host, stood where boxman
starts a process (``shell_answered_by``, ``answered_by``), and one answer
for every command (``shell_answering``).
"""

from __future__ import annotations

import subprocess
import types
from unittest.mock import MagicMock

import invoke
import pytest

import boxman.utils.shell as boxman_shell
import conftest
from boxman.providers.libvirt.import_image import ImageImporter
from fakes.libvirt_host import FakeHost, Result
from fakes.shell_doubles import (
    answered_by,
    shell_answered_by,
    shell_answering,
)

pytest_plugins = ["pytester"]


def test_the_double_is_given_the_command_and_how_it_was_run():
    asked = []

    def run(command, **kwargs):
        asked.append((command, kwargs))
        return Result(stdout="vm01\n")

    with shell_answered_by(run) as shell:
        result = boxman_shell.run("sudo -n virsh list --name", hide=True,
                                  warn=True)

    assert (result.stdout, result.ok) == ("vm01\n", True)
    assert asked == [("sudo -n virsh list --name",
                      {"hide": True, "warn": True, "in_stream": False})]
    # the fake shell kept it too
    assert shell.ran("virsh", "list").sudo is True
    assert boxman_shell._run.__module__ == "boxman.utils.shell"


@pytest.mark.parametrize("result, code", [
    (Result(stderr="error: failed\n", code=3), 3),
    (types.SimpleNamespace(stdout="", ok=False), 1),
    (types.SimpleNamespace(stdout="", ok=True), 0),
    # a mocked result whose return code says nothing: `ok` decides
    (MagicMock(stdout="", stderr="", ok=False, return_code=0), 1),
    (MagicMock(stdout="", stderr="", ok=False), 1),
], ids=["a-return-code", "only-ok-false", "only-ok-true",
        "a-return-code-of-0-that-is-not-ok", "a-mock-with-no-return-code"])
def test_what_the_command_exits_with_is_the_doubles_answer(result, code):
    with shell_answered_by(lambda command, **kwargs: result):
        got = boxman_shell.run("virsh domstate vm01", warn=True)
    assert (got.return_code, got.ok) == (code, code == 0)


@pytest.mark.parametrize("result, ok", [
    (None, True),
    (types.SimpleNamespace(), True),
    (types.SimpleNamespace(ok=True), True),
    (MagicMock(), True),
    (types.SimpleNamespace(ok=False), False),
], ids=["nothing", "an-object-that-says-nothing", "only-ok",
        "a-mock-told-nothing", "only-ok-false"])
def test_what_the_double_does_not_say_is_a_command_that_printed_nothing(
        result, ok):
    """Many doubles return only what the code under test reads."""
    with shell_answered_by(lambda command, **kwargs: result):
        got = boxman_shell.run("virsh list", warn=True)
    assert (got.ok, got.stdout, got.stderr) == (ok, "", "")


def test_a_failure_raises_unless_the_command_was_run_with_warn():
    """As the real runner does, and as a mock given as ``side_effect`` did
    not: it handed the failed result back."""
    refused = Result(stderr="sudo: a password is required\n", code=1)
    with shell_answered_by(lambda command, **kwargs: refused):
        with pytest.raises(invoke.exceptions.UnexpectedExit) as raised:
            boxman_shell.run("sudo -n virsh list")
    assert raised.value.result.stderr == "sudo: a password is required\n"


def test_what_the_double_raises_is_raised():
    def run(command, **kwargs):
        raise AssertionError(f"the fake host cannot run: {command}")

    with pytest.raises(AssertionError, match="cannot run: qemu-img info x"):
        with shell_answered_by(run):
            boxman_shell.run("qemu-img info x", warn=True)
    assert boxman_shell._run.__module__ == "boxman.utils.shell"


def _importer() -> ImageImporter:
    """An importer with only what ``check_vm_exists`` reads. It catches
    ``Exception`` around the command it runs, and answers False."""
    importer = ImageImporter.__new__(ImageImporter)
    importer.uri = "qemu:///system"
    importer._log_warning = lambda message: None
    return importer


def _refuse(command, **kwargs):
    raise AssertionError(f"the fake host cannot run: {command}")


def test_a_refusal_the_code_under_test_swallows_fails_at_the_end_of_the_block():
    """The double refused ``virsh list``, ``check_vm_exists`` caught that
    and answered False, and the test passed as though the command had been
    answered. The fake shell keeps what an answer refuses."""
    with pytest.raises(pytest.fail.Exception) as raised:
        with shell_answered_by(_refuse) as shell:
            assert _importer().check_vm_exists("vm1") is False

    line = f"{boxman_shell.ENGLISH} virsh -c qemu:///system list --all --name"
    assert (f"    {line}   [in: LC_ALL=C.UTF-8, LANGUAGE=]\n"
            f"        AssertionError: the fake host cannot run: {line}"
            ) in str(raised.value)
    (call,) = shell.unexpected
    assert isinstance(call.refused, AssertionError)
    assert boxman_shell._run.__module__ == "boxman.utils.shell"


def test_the_fake_hosts_own_refusal_is_one():
    with pytest.raises(pytest.fail.Exception,
                       match="the fake host cannot run: frobnicate --now"):
        with shell_answered_by(FakeHost().run):
            try:
                boxman_shell.run("frobnicate --now", warn=True)
            except Exception:
                pass


def test_a_double_that_raises_oserror_is_a_command_that_cannot_be_run():
    """Not a refusal. The code under test handles it as it handles the real
    thing, and the block ends as any other."""
    def run(command, **kwargs):
        raise OSError(2, "No such file or directory", "virsh")

    with shell_answered_by(run) as shell:
        assert _importer().check_vm_exists("vm1") is False

    assert shell.unexpected == []
    assert [call.program for call in shell.calls] == ["virsh"]


_AS_A_TEST_WOULD_WRITE_IT = """
from boxman.providers.libvirt.import_image import ImageImporter
from fakes.shell_doubles import shell_answered_by


def importer():
    importer = ImageImporter.__new__(ImageImporter)
    importer.uri = "qemu:///system"
    importer._log_warning = lambda message: None
    return importer


def test_with_a_double_that_refuses():
    def refuse(command, **kwargs):
        raise AssertionError(f"the fake host cannot run: {command}")

    with shell_answered_by(refuse):
        assert importer().check_vm_exists("vm1") is False


def test_with_a_double_that_cannot_run_the_program():
    def run(command, **kwargs):
        raise OSError(2, "No such file or directory", "virsh")

    with shell_answered_by(run):
        assert importer().check_vm_exists("vm1") is False
"""


def test_a_test_whose_double_refused_a_command_fails(pytester):
    """As the test that found this was written: it passed."""
    pytester.makepyfile(_AS_A_TEST_WOULD_WRITE_IT)
    result = pytester.runpytest_inprocess("-p", "no:randomly",
                                          plugins=[conftest])

    result.assert_outcomes(passed=1, failed=1)
    text = result.stdout.str()
    assert "FAILED" in text and "::test_with_a_double_that_refuses" in text
    assert ("the fake host cannot run: LC_ALL=C.UTF-8 LANGUAGE= "
            "virsh -c qemu:///system list --all --name") in text


class TestWithTheFixture:
    """``answered_by``: the same, for a test that has ``fake_shell``."""

    def test_the_double_answers_every_command(self, fake_shell):
        asked = []

        def run(command, **kwargs):
            asked.append((command, kwargs.get("warn")))
            return Result(stdout="vm01\n")

        answered_by(fake_shell, run)

        got = boxman_shell.run("virsh list --name", warn=True)

        assert got.stdout == "vm01\n"
        assert asked == [("virsh list --name", True)]
        assert fake_shell.commands == ["virsh list --name"]

    def test_an_answer_given_by_words_comes_before_the_double(
            self, fake_shell):
        answered_by(fake_shell,
                    lambda command, **kwargs: Result(stdout="the double\n"))
        fake_shell.on("virsh", "list", stdout="the test\n")

        assert boxman_shell.run("virsh list").stdout == "the test\n"
        assert boxman_shell.run("virsh domstate vm01").stdout == "the double\n"

    def test_a_refusal_is_kept_there_too(self, fake_shell):
        answered_by(fake_shell, _refuse)
        assert _importer().check_vm_exists("vm1") is False

        (call,) = fake_shell.unexpected
        assert isinstance(call.refused, AssertionError)
        fake_shell.unexpected.clear()


class TestOneAnswerForEveryCommand:
    """``shell_answering``: for the test that gave every command one result,
    whatever the command was."""

    def test_every_command_prints_and_exits_as_given(self):
        with shell_answering(stdout="{}", stderr="careful\n") as shell:
            first = boxman_shell.run("docker compose ps")
            second = boxman_shell.run("sudo virsh list")

        assert [(got.stdout, got.stderr, got.ok)
                for got in (first, second)] == [("{}", "careful\n", True)] * 2
        assert shell.commands == ["docker compose ps", "sudo virsh list"]
        assert boxman_shell._run.__module__ == "boxman.utils.shell"

    def test_what_every_command_prints_can_be_bytes(self):
        with shell_answering(stdout=b"\xff\x00", stderr=b"\x89"):
            done = _as_boxman(
                "done = subprocess.run(['oras', 'pull'],"
                " capture_output=True)")["done"]
        assert (done.stdout, done.stderr) == (b"\xff\x00", b"\x89")

    def test_with_nothing_given_every_command_succeeds(self):
        with shell_answering() as shell:
            got = boxman_shell.run("anything at all")
        assert (got.ok, got.stdout, got.stderr) == (True, "", "")
        assert shell.unexpected == []

    def test_a_failure_raises_unless_the_command_was_run_with_warn(self):
        with shell_answering(code=3, stderr="no space\n"):
            got = boxman_shell.run("qemu-img create x", warn=True)
            with pytest.raises(invoke.exceptions.UnexpectedExit):
                boxman_shell.run("qemu-img create x")
        assert (got.return_code, got.stderr) == (3, "no space\n")

    def test_an_exception_for_every_command(self):
        with shell_answering(raises=OSError("no shell")) as shell:
            with pytest.raises(OSError, match="no shell"):
                boxman_shell.run("virsh list", warn=True)
        assert shell.unexpected == []


def _as_boxman(source: str) -> dict:
    """Run *source* as a module of boxman would."""
    scope = {"__name__": "boxman.providers.libvirt.somewhere",
             "subprocess": subprocess}
    exec(source, scope)
    return scope


class TestOnlyTheCommandsThatAreTheWords:
    """Given the words of a command, as ``FakeShell.on`` takes them, each
    helper answers those commands and no other."""

    @staticmethod
    def _pushed(command, **kwargs):
        return Result(stdout="pushed\n")

    def test_a_double_for_a_block(self):
        with pytest.raises(pytest.fail.Exception, match="skopeo login"):
            with shell_answered_by(self._pushed, "oras", "push"):
                assert boxman_shell.run("oras push r/i d.qcow2").stdout == "pushed\n"
                boxman_shell.run("skopeo login r.example")

    def test_a_double_for_the_fixture(self, fake_shell):
        answered_by(fake_shell, self._pushed, "oras", "push")
        assert boxman_shell.run("oras push r/i d.qcow2").stdout == "pushed\n"
        with pytest.raises(pytest.fail.Exception, match="oras pull r/i"):
            boxman_shell.run("oras pull r/i")
        fake_shell.unexpected.clear()

    def test_one_answer(self):
        with pytest.raises(pytest.fail.Exception, match="skopeo login"):
            with shell_answering("oras", "push", stdout="pushed\n") as shell:
                assert boxman_shell.run("oras push r/i d.qcow2").stdout == "pushed\n"
                assert shell.ran("oras", "push").argv[-1] == "d.qcow2"
                boxman_shell.run("skopeo login r.example")


class TestADoubleWrittenForSubprocessRun:
    """``argv=True``: it is given the command's words, and says what the
    command exited with as ``subprocess`` does."""

    @staticmethod
    def _oras(asked, returncode=0, stdout="out", stderr="err"):
        def run(argv, **kwargs):
            asked.append((argv, kwargs))
            return types.SimpleNamespace(
                returncode=returncode, stdout=stdout, stderr=stderr)
        return run

    def test_it_is_given_the_words_and_how_the_command_was_run(self):
        asked = []
        with shell_answered_by(self._oras(asked, returncode=3), "oras",
                               argv=True):
            done = _as_boxman(
                "done = subprocess.run(['oras', 'pull', 'r/i'],"
                " capture_output=True, text=True)")["done"]

        assert (done.returncode, done.stdout, done.stderr) == (3, "out", "err")
        assert asked == [(["oras", "pull", "r/i"],
                          {"capture_output": True, "text": True})]

    def test_the_words_are_the_same_when_the_command_goes_through_the_shell(
            self):
        """So the double stays as it is when its caller moves from
        ``subprocess.run`` to boxman's own ``run()``."""
        asked = []
        with shell_answered_by(self._oras(asked), "oras", argv=True):
            got = boxman_shell.run("sudo oras pull 'r/my image'", hide=True)

        assert [argv for argv, _kwargs in asked] == [
            ["oras", "pull", "r/my image"]]
        assert (got.return_code, got.stdout) == (0, "out")

    def test_with_the_fixture(self, fake_shell):
        asked = []
        answered_by(fake_shell, self._oras(asked), "docker", "run", argv=True)
        _as_boxman("subprocess.run(['docker', 'run', '--rm', 'alpine'])")
        assert [argv for argv, _kwargs in asked] == [
            ["docker", "run", "--rm", "alpine"]]

    def test_bytes_it_says_the_command_printed_are_what_it_printed(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, b"out\n", b"")

        with shell_answered_by(run, argv=True):
            done = _as_boxman(
                "done = subprocess.run(['uname'], capture_output=True)")["done"]
        assert (done.stdout, done.stderr) == (b"out\n", b"")

    def test_bytes_that_are_not_text_come_back_unchanged(self):
        """As it was found on #330: they were decoded on their way through
        the fake shell, which raised where the real call returns them."""
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv, 0, b"\xff\x00\x89PNG", b"")

        with shell_answered_by(run, "oras", argv=True):
            done = _as_boxman(
                "done = subprocess.run(['oras', 'blob', 'fetch', 'r@d',"
                " '--output', '-'], capture_output=True)")["done"]
        assert (done.stdout, done.stderr) == (b"\xff\x00\x89PNG", b"")
