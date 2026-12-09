"""
A test's own double for a host, stood where boxman starts a process.

Several test files have a double that takes a command line and returns what
it prints and exits with: ``FakeHost.run`` in ``fakes.libvirt_host``, and
others that only one file uses. They were installed under one module's name
for the shell function (``commands._shell_run``).
:func:`shell_answered_by` installs one through the fake shell of
``fakes.shell`` instead, so the test does not name that module, and a
failure is raised as the real runner raises it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

from fakes.shell import Answer, Call, FakeShell


@contextlib.contextmanager
def shell_answered_by(run: Callable[..., Any]) -> Iterator[FakeShell]:
    """
    A fake shell for the block, in which *run* answers every command.

    Args:
        run: Called with the command line as boxman built it and the keyword
            arguments it was run with. Returns an object with ``stdout``,
            and ``stderr`` and ``return_code`` or ``ok`` as far as it has
            them; or raises, as a command that cannot be run does.

    A double refuses a command it does not know with an ``AssertionError``,
    as the ones here do. The fake shell keeps a refusal (``fakes.shell``,
    ``REFUSALS``), so the test fails at the end of the block even when the
    code under test caught it. Anything else *run* raises is what running
    the command raised: an ``OSError`` for a program that is not there.
    """
    def answer(call: Call) -> Answer:
        result = run(call.command, **call.kwargs)
        code = getattr(result, "return_code", None)
        if not isinstance(code, int) or isinstance(code, bool):
            code = 0 if getattr(result, "ok", True) else 1
        if code == 0 and not getattr(result, "ok", True):
            code = 1
        return Answer(result.stdout, getattr(result, "stderr", ""), code)

    with FakeShell() as shell:
        shell.on(when=lambda call: True, does=answer)
        yield shell
