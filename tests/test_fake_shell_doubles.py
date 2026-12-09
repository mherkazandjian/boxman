"""
``fakes.shell_doubles.shell_answered_by``: a test's own double for a host,
stood where boxman starts a process.
"""

from __future__ import annotations

import types
from unittest.mock import MagicMock

import invoke
import pytest

import boxman.utils.shell as boxman_shell
import conftest
from boxman.providers.libvirt.import_image import ImageImporter
from fakes.libvirt_host import FakeHost, Result
from fakes.shell_doubles import shell_answered_by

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

    assert ("    virsh -c qemu:///system list --all --name\n"
            "        AssertionError: the fake host cannot run: "
            "virsh -c qemu:///system list --all --name") in str(raised.value)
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
    assert ("the fake host cannot run: "
            "virsh -c qemu:///system list --all --name") in text
