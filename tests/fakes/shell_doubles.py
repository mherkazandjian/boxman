"""
A test's own double for a host, stood where boxman starts a process.

Several test files have a double that takes a command line and returns what
it prints and exits with: ``FakeHost.run`` in ``fakes.libvirt_host``, and
others that only one file uses. They were installed under one module's name
for the shell function (``commands._shell_run``).
:func:`shell_answered_by` installs one through the fake shell of
``fakes.shell`` instead, so the test does not name that module, and a
failure is raised as the real runner raises it. :func:`answered_by` does
the same for a test that has the ``fake_shell`` fixture.

:func:`shell_answering` is for the test that gave every command one result
(``return_value=``), whatever the command was.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

from fakes.shell import Answer, Call, FakeShell


def _every_command(_call: Call) -> bool:
    return True


def _text(printed: Any) -> str:
    """What a double's result says the command printed; a mock that was not
    told says nothing."""
    return printed if isinstance(printed, str) else ""


def _answer_of(run: Callable[..., Any]) -> Callable[[Call], Answer]:
    """*run*, as what ``FakeShell.on(does=)`` takes."""
    def answer(call: Call) -> Answer:
        result = run(call.command, **call.kwargs)
        code = getattr(result, "return_code", None)
        if not isinstance(code, int) or isinstance(code, bool):
            code = 0 if getattr(result, "ok", True) else 1
        if code == 0 and not getattr(result, "ok", True):
            code = 1
        return Answer(_text(getattr(result, "stdout", "")),
                      _text(getattr(result, "stderr", "")), code)
    return answer


@contextlib.contextmanager
def shell_answered_by(run: Callable[..., Any]) -> Iterator[FakeShell]:
    """
    A fake shell for the block, in which *run* answers every command.

    Args:
        run: Called with the command line as boxman built it and the keyword
            arguments it was run with. What it returns says how the command
            ended, as far as it says: ``stdout``, ``stderr``, and
            ``return_code`` or ``ok``. A command it says nothing of
            succeeded and printed nothing. Or it raises, as a command that
            cannot be run does.

    A double refuses a command it does not know with an ``AssertionError``,
    as the ones here do. The fake shell keeps a refusal (``fakes.shell``,
    ``REFUSALS``), so the test fails at the end of the block even when the
    code under test caught it. Anything else *run* raises is what running
    the command raised: an ``OSError`` for a program that is not there.
    """
    with FakeShell() as shell:
        answered_by(shell, run)
        yield shell


def answered_by(shell: FakeShell, run: Callable[..., Any]) -> None:
    """Have *run* answer every command of *shell*, as
    :func:`shell_answered_by` does for a block: for a test that has the
    ``fake_shell`` fixture."""
    shell.on(when=_every_command, does=_answer_of(run))


@contextlib.contextmanager
def shell_answering(stdout: str = "", stderr: str = "", code: int = 0,
                    raises: BaseException | type[BaseException] | None = None
                    ) -> Iterator[FakeShell]:
    """
    A fake shell for the block, in which every command has this one answer:
    it prints *stdout* and *stderr* and exits with *code*, or the call
    raises *raises*. With nothing given, every command succeeds.

    For a test that does not care which command it is. One that does gives
    its answers by the command's words, with ``FakeShell.on``.
    """
    with FakeShell() as shell:
        shell.on(when=_every_command, stdout=stdout, stderr=stderr, code=code,
                 raises=raises)
        yield shell
