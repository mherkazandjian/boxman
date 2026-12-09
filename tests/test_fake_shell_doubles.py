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
from fakes.libvirt_host import Result
from fakes.shell_doubles import shell_answered_by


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
