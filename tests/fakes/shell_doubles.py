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

Each takes the words of a command, as ``FakeShell.on`` does, and then
answers those commands only: anything else boxman runs fails the test. A
double written for ``subprocess.run`` is given the command's words in place
of its line with ``argv=True``.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

from fakes.shell import Answer, Call, FakeShell


def _every_command(_call: Call) -> bool:
    return True


def _printed(printed: Any) -> str | bytes:
    """What a double's result says the command printed, as text or as bytes,
    whichever it says; a mock that was not told says nothing. The fake shell
    hands bytes back as the real call would (``fakes.shell``)."""
    return printed if isinstance(printed, (str, bytes)) else ""


def _exit_status(result: Any) -> int:
    """What a double's result says the command exited with: ``return_code``
    as invoke has it, ``returncode`` as ``subprocess`` has it, or ``ok``."""
    for name in ("return_code", "returncode"):
        code = getattr(result, name, None)
        if isinstance(code, int) and not isinstance(code, bool):
            return 1 if code == 0 and not getattr(result, "ok", True) else code
    return 0 if getattr(result, "ok", True) else 1


def _answer_of(run: Callable[..., Any], argv: bool
               ) -> Callable[[Call], Answer]:
    """*run*, as what ``FakeShell.on(does=)`` takes."""
    def answer(call: Call) -> Answer:
        result = run(call.argv if argv else call.command, **call.kwargs)
        return Answer(_printed(getattr(result, "stdout", "")),
                      _printed(getattr(result, "stderr", "")),
                      _exit_status(result))
    return answer


@contextlib.contextmanager
def shell_answered_by(run: Callable[..., Any], *words: str,
                      argv: bool = False) -> Iterator[FakeShell]:
    """
    A fake shell for the block, in which *run* answers every command, or
    the commands that are *words* and no other.

    Args:
        run: Called with the command line as boxman built it and the keyword
            arguments it was run with. What it returns says how the command
            ended, as far as it says: ``stdout`` and ``stderr``, as text or
            as bytes, and ``return_code``, ``returncode`` or ``ok``. A
            command it says nothing of succeeded and printed nothing. Or it
            raises, as a command that cannot be run does.
        words: As for ``FakeShell.on``: the program, then words of its argv.
        argv: Give *run* the command's words (``call.argv``) in place of its
            line: for a double written for ``subprocess.run``. They are the
            same list when the command is run through the shell instead.

    A double refuses a command it does not know with an ``AssertionError``,
    as the ones here do. The fake shell keeps a refusal (``fakes.shell``,
    ``REFUSALS``), so the test fails at the end of the block even when the
    code under test caught it. Anything else *run* raises is what running
    the command raised: an ``OSError`` for a program that is not there.
    """
    with FakeShell() as shell:
        answered_by(shell, run, *words, argv=argv)
        yield shell


def answered_by(shell: FakeShell, run: Callable[..., Any], *words: str,
                argv: bool = False) -> None:
    """Have *run* answer the commands of *shell*, as
    :func:`shell_answered_by` does for a block: for a test that has the
    ``fake_shell`` fixture."""
    shell.on(*words, when=None if words else _every_command,
             does=_answer_of(run, argv))


@contextlib.contextmanager
def shell_answering(*words: str, stdout: str | bytes = "",
                    stderr: str | bytes = "", code: int = 0,
                    raises: BaseException | type[BaseException] | None = None
                    ) -> Iterator[FakeShell]:
    """
    A fake shell for the block, in which every command, or the commands
    that are *words* and no other, has this one answer: it prints *stdout*
    and *stderr* and exits with *code*, or the call raises *raises*. With
    nothing given, every command succeeds.

    For a test with one answer to give. One with several gives them by the
    commands' words, with ``FakeShell.on``.
    """
    with FakeShell() as shell:
        shell.on(*words, when=None if words else _every_command,
                 stdout=stdout, stderr=stderr, code=code, raises=raises)
        yield shell
