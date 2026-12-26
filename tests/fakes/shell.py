"""
One fake for the commands boxman runs.

boxman starts a process in two places:

* ``boxman.utils.shell._run``, which is under both
  :func:`boxman.utils.shell.run` and :func:`boxman.utils.shell.run_stoppable`,
  whatever name a module imports them by (``run``, ``_shell_run``);
* ``subprocess.run``, which a few modules call themselves. It is read as
  ``subprocess`` reads it: a list is the command's words; a string is a
  command line only with ``shell=True``, and otherwise the name of one
  program.

:class:`FakeShell` stands at both. A test that uses it does not name the
module whose command it answers, so it stays as it is when that module's
private ``_shell_run`` is renamed, merged with another or removed.

A test says what a command answers by the words of its argv, and reads back
what was run::

    def test_the_disk_is_made_before_the_install(fake_shell):
        fake_shell.on("qemu-img", "create")
        fake_shell.on("virt-install", stderr="no kvm here", code=1)

        assert vm.create() is False

        assert [call.program for call in fake_shell.calls] == [
            "qemu-img", "virt-install"]
        assert fake_shell.ran("qemu-img").argv[-1] == "20G"

A command no answer was given for fails the test at once, naming it. It is
not run, and it is never answered as though it had worked. If the code under
test swallows that failure, the test fails when it ends instead.

An answer can refuse its command as well. An ``AssertionError``, or
``pytest.fail``, out of what ``does=`` calls, or given as ``raises=``, is the
test saying that the command must not be run. It is raised where the command
was run, and it is kept: code that catches ``Exception`` swallows an
``AssertionError``, so the test fails when it ends here too. Any other
exception an answer raises is what running the command raised: an
``OSError`` for a program that is not there, a timeout.

What wraps a command is taken off before it is matched, and kept on the
call: ``exec``, ``sudo``, ``docker exec <container>``, ``sh -c``, and each
``NAME=value`` the shell sets for it. So the answer for ``virsh list`` is the
same whether boxman runs it as itself, with ``sudo``, in the libvirt
container or in another locale.

A command line is often several commands: ``cd dir && guard || exit 97;
qemu-img create ...``. An answer is for a line that has its command
anywhere in it, and the line is run, and answered, once.

The fake fails as the real runner does. A command that exits non-zero raises
``invoke.exceptions.UnexpectedExit`` unless it was run with ``warn=True``,
and ``subprocess.CalledProcessError`` when it was run with ``check=True``.

What a command prints is given as text, or as the bytes themselves. Bytes
come back as the real call hands them back. ``subprocess.run`` gives them
unchanged unless it was asked for text; then it decodes them as the call
says, raises where they do not decode, and makes every newline ``\\n``.
boxman's runner always gives text, as invoke decodes it: what does not
decode is replaced.

Not covered: a test that still patches ``invoke.run`` keeps its stand-in for
:func:`~boxman.utils.shell.run`, which asks ``invoke.run`` first when it is
patched; and a command run in another process (a ``multiprocessing`` worker)
is answered there, but not recorded here.
"""

from __future__ import annotations

import locale
import os
import re
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import invoke
import pytest

import boxman.utils.shell as boxman_shell

#: the options of ``sudo`` that take a value
_SUDO_VALUED = ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t")
#: the options of ``docker exec`` that take a value
_DOCKER_EXEC_VALUED = ("-u", "--user", "-e", "--env", "-w", "--workdir",
                       "--env-file", "--detach-keys")
_SHELLS = ("sh", "bash", "dash")
#: what stands between the commands of one command line
_BETWEEN_COMMANDS = ("&&", "||", ";", "|", "&")
#: a word the shell takes for an assignment, before the command it is for
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)

#: Whether the test's own call failed, which ``conftest.py`` notes for the
#: ``fake_shell`` fixture.
CALL_FAILED = pytest.StashKey[bool]()

#: What an answer raises to refuse its command. Anything else it raises is
#: what running the command raised.
REFUSALS = (AssertionError, pytest.fail.Exception)


@dataclass(frozen=True)
class Answer:
    """What a command prints, as text or as the bytes themselves, and what
    it exits with."""
    stdout: str | bytes = ""
    stderr: str | bytes = ""
    code: int = 0


def _as_subprocess_reads(printed: str | bytes, kwargs: dict[str, Any]
                         ) -> str | bytes:
    """
    *printed*, as ``subprocess.run`` hands it back to a call made with
    *kwargs* that captured it.

    A call that did not ask for text gets the bytes as they are. One that
    did (``text``, ``universal_newlines``, ``encoding`` or ``errors``) gets
    them decoded with its ``encoding``, the locale's by default, and its
    ``errors``, strict by default, and then every newline made ``\\n``.
    Bytes that do not decode raise ``UnicodeDecodeError``, there as here.

    Only bytes are read so. Text given for an answer is what a text call
    reads, as it is, and a call that did not ask for text gets it encoded.
    """
    text = bool(kwargs.get("text") or kwargs.get("universal_newlines")
                or kwargs.get("encoding") or kwargs.get("errors"))
    if not isinstance(printed, bytes):
        return printed if text else printed.encode()
    if not text:
        return printed
    decoded = printed.decode(
        kwargs.get("encoding") or locale.getpreferredencoding(False),
        kwargs.get("errors") or "strict")
    return decoded.replace("\r\n", "\n").replace("\r", "\n")


def _as_invoke_reads(printed: str | bytes, kwargs: dict[str, Any]) -> str:
    """
    *printed*, as invoke's runner hands it back to a call made with
    *kwargs*: always text.

    invoke decodes each read of a command's output on its own, a thousand
    bytes at a time, with the call's ``encoding`` or the locale's, and
    replaces what does not decode. So a character that two reads share
    comes out as replacement characters. It translates no newline. The
    reads here are those of a program that prints everything at once.

    Only bytes are read so. Anything else is handed back as it was given:
    text, and the ``None`` of a test whose command gave no output at all.
    """
    if not isinstance(printed, bytes):
        return printed
    encoding = kwargs.get("encoding") or invoke.runners.default_encoding()
    size = invoke.runners.Runner.read_chunk_size
    return "".join(printed[at:at + size].decode(encoding, "replace")
                   for at in range(0, len(printed), size))


@dataclass
class Call:
    """One command line boxman ran."""
    #: the command line as boxman built it
    command: str
    #: The words of the command, once :attr:`wrappers` are taken off. Of a
    #: line of several commands, the one the answer was given for, and the
    #: first for a call that got no answer. While a ``when=`` is being
    #: asked, it is the command the question is about.
    argv: list[str]
    #: every command of the line, each as :attr:`argv` is
    simple: list[list[str]]
    #: what wrapped them, outermost first: ``"exec"``, ``"sudo"``,
    #: ``"docker exec <container>"``, ``"bash -c"``, and each assignment
    #: the shell made for the command, as written: ``"LC_ALL=C"``
    wrappers: list[str]
    #: ``"shell"`` for ``boxman.utils.shell``, ``"subprocess"`` for
    #: ``subprocess.run``
    via: str
    #: the keyword arguments it was run with: ``warn``, ``hide``, ``env``,
    #: ``timeout``; or ``check``, ``capture_output``, ``cwd``, ``input``
    kwargs: dict[str, Any]
    #: what its answer refused it with, if it did (:data:`REFUSALS`)
    refused: BaseException | None = None

    @property
    def program(self) -> str:
        """The program, without the directory it was named in."""
        return os.path.basename(self.argv[0]) if self.argv else ""

    @property
    def sudo(self) -> bool:
        return "sudo" in self.wrappers

    @property
    def assigned(self) -> dict[str, str]:
        """The variables the line sets for its command, ``NAME=value``
        before it, by name. :attr:`wrappers` keeps where each one stands:
        before a ``sudo``, it is in sudo's environment, which sudo filters."""
        return dict(wrapper.split("=", 1) for wrapper in self.wrappers
                    if _ASSIGNMENT.fullmatch(wrapper))

    @property
    def container(self) -> str | None:
        """The container it was run in with ``docker exec``, if any."""
        for wrapper in self.wrappers:
            if wrapper.startswith("docker exec "):
                return wrapper[len("docker exec "):]
        return None

    def __str__(self) -> str:
        return self.command


def _split(argv: list[str]) -> list[list[str]]:
    """The commands in the words of a command line: what ``&&``, ``||``,
    ``;`` and ``|`` stand between."""
    commands: list[list[str]] = []
    current: list[str] = []
    for word in argv:
        if word in _BETWEEN_COMMANDS:
            commands.append(current)
            current = []
        elif len(word) > 1 and word.endswith(";"):
            commands.append([*current, word[:-1]])
            current = []
        else:
            current.append(word)
    commands.append(current)
    return [command for command in commands if command]


def _parse(argv: list[str]) -> tuple[list[list[str]], list[str]]:
    """The commands in *argv*, each without what wraps it, and everything
    that wrapped one."""
    commands: list[list[str]] = []
    wrappers: list[str] = []
    for part in _split(argv):
        inner, taken = _unwrap(part)
        if len(_split(inner)) > 1:
            # the script of an `sh -c`, which is commands in its turn
            inner_commands, more = _parse(inner)
            commands += inner_commands
            taken = taken + more
        else:
            commands.append(inner)
        wrappers += [wrapper for wrapper in taken if wrapper not in wrappers]
    return commands, wrappers


def _unwrap(argv: list[str]) -> tuple[list[str], list[str]]:
    """*argv* without what wraps the command, and what that was."""
    wrappers: list[str] = []
    while len(argv) > 1:
        head = os.path.basename(argv[0])
        if _ASSIGNMENT.fullmatch(argv[0]):
            wrappers.append(argv[0])
            argv = argv[1:]
        elif head == "exec":
            wrappers.append("exec")
            argv = argv[1:]
        elif head == "sudo":
            at = 1
            while at < len(argv) and argv[at].startswith("-"):
                at += 2 if argv[at] in _SUDO_VALUED else 1
            if at >= len(argv):
                break
            wrappers.append("sudo")
            argv = argv[at:]
        elif head == "docker" and argv[1] == "exec":
            at = 2
            while at < len(argv) and argv[at].startswith("-"):
                at += 2 if argv[at] in _DOCKER_EXEC_VALUED else 1
            if at + 1 >= len(argv):
                break
            wrappers.append(f"docker exec {argv[at]}")
            argv = argv[at + 1:]
        elif head in _SHELLS and len(argv) >= 3 and argv[1] == "-c":
            try:
                inner = shlex.split(argv[2])
            except ValueError:
                break
            if not inner:
                break
            wrappers.append(f"{head} -c")
            argv = inner
        else:
            break
    return argv, wrappers


class _Rule:
    """An answer, and the commands it is for. Used as a context manager, it
    is withdrawn at the end of the block."""

    def __init__(self, shell: FakeShell, words: tuple[str, ...],
                 when: Callable[[Call], bool] | None, answer: Answer,
                 raises: BaseException | type[BaseException] | None,
                 does: Callable[[Call], Any] | None) -> None:
        self.shell, self.words, self.when = shell, words, when
        self.answer, self.raises, self.does = answer, raises, does

    def command_of(self, call: Call) -> list[str] | None:
        """The command of *call* this is for, or None when it is for none
        of them: the first one that is :attr:`words` and that
        :attr:`when` is true of."""
        # a line with no command in it is still asked about, as one of none
        for argv in call.simple or [[]]:
            if self.words:
                if not argv or os.path.basename(argv[0]) != self.words[0]:
                    continue
                rest = iter(argv[1:])
                # each word in turn, somewhere after the one before it
                if not all(word in rest for word in self.words[1:]):
                    continue
            if self.when is None or self._when_asked_of(call, argv):
                return argv
        return None

    def _when_asked_of(self, call: Call, argv: list[str]) -> bool:
        """What :attr:`when` says of *call* as the command *argv* of it."""
        seen = call.argv
        call.argv = argv
        try:
            return bool(self.when(call))
        finally:
            call.argv = seen

    def matches(self, call: Call) -> bool:
        return self.command_of(call) is not None

    @property
    def weight(self) -> int:
        return len(self.words) + (self.when is not None)

    def __str__(self) -> str:
        return " ".join(self.words) + (" (when ...)" if self.when else "")

    def __enter__(self) -> _Rule:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shell.forget(self)


class FakeShell:
    """
    See the module docstring. A test gets one from the ``fake_shell``
    fixture. A helper that is not given the fixture stands one in for a
    block, which fails on leaving if a command in it had no answer::

        with FakeShell() as shell:
            shell.on("virsh", "list", stdout="vm01\n")
            ...
    """

    def __init__(self) -> None:
        #: every command that was run, in order
        self.calls: list[Call] = []
        #: those of them no answer was given for, or whose answer refused
        #: them
        self.unexpected: list[Call] = []
        self._rules: list[_Rule] = []
        self._lock = threading.Lock()
        self._real_subprocess_run = subprocess.run
        self._own_patches: pytest.MonkeyPatch | None = None

    def __enter__(self) -> FakeShell:
        self._own_patches = pytest.MonkeyPatch()
        self.install(self._own_patches)
        return self

    def __exit__(self, raised: type[BaseException] | None,
                 *_exc: object) -> None:
        self._own_patches.undo()
        self._own_patches = None
        if raised is None:
            self.verify()

    # -- what a command answers ----------------------------------------------

    def on(self, *words: str, stdout: str | bytes = "",
           stderr: str | bytes = "", code: int = 0,
           raises: BaseException | type[BaseException] | None = None,
           does: Callable[[Call], Any] | None = None,
           when: Callable[[Call], bool] | None = None) -> _Rule:
        """
        Give the answer of the commands that are *words*: the program, then
        words of its argv, each somewhere after the one before it.
        ``on("virsh", "domstate")`` is for ``virsh -c qemu:///system domstate
        vm01``, and for ``/usr/bin/virsh domstate vm02``.

        With no more than that, the command succeeds and prints nothing.

        Args:
            words: The program and words of its argv. None at all, with
                *when*, for any program.
            stdout: What it prints: text, or the bytes themselves, which a
                call gets as the real one hands them back (the module
                docstring says how).
            stderr: What it prints on stderr, likewise.
            code: Its exit status.
            raises: An exception the call raises instead of returning: a
                timeout, a program that is not installed.
            does: Called with the :class:`Call` in place of a fixed answer,
                for one that depends on the command or on what ran before.
                It returns None for *stdout*, *stderr* and *code* as given
                here, a string or bytes for what the command prints, or an
                :class:`Answer`. What it raises, the call raises.
            when: Called with the :class:`Call`; the answer is for the
                commands it is true of. It is asked about one command at a
                time, with ``call.argv`` that command: each command of the
                line that is *words*, in turn, until it is true of one. With
                no *words*, each command of the line. It may be asked more
                than once about a call, so it only looks.

        Of two answers for one command, the one given with more words is
        used, and of two with as many, the one given last: a test can give
        another answer than its file's default.

        An answer that raises an ``AssertionError`` or calls ``pytest.fail``,
        through *does* or as *raises*, refuses the command. The call is kept
        in :attr:`unexpected`, with :attr:`Call.refused`, and the test fails
        when it ends if nothing else has failed it: the code under test may
        have caught the refusal. Any other exception is what running the
        command raised, and is not kept.

        Returns:
            The answer, which is withdrawn at the end of a ``with`` block
            that it is the subject of.
        """
        if not words and when is None:
            raise TypeError("on() takes the program's name, or when=")
        rule = _Rule(self, words, when, Answer(stdout, stderr, code), raises,
                     does)
        with self._lock:
            self._rules.append(rule)
        return rule

    def forget(self, rule: _Rule) -> None:
        """Withdraw an answer :meth:`on` gave."""
        with self._lock:
            if rule in self._rules:
                self._rules.remove(rule)

    # -- what was run --------------------------------------------------------

    @property
    def commands(self) -> list[str]:
        """The command lines that were run, in order, as boxman built them."""
        return [call.command for call in self.calls]

    def runs(self, *words: str,
             when: Callable[[Call], bool] | None = None) -> list[Call]:
        """The calls that are *words* (as for :meth:`on`), in order."""
        rule = _Rule(self, words, when, Answer(), None, None)
        return [call for call in self.calls if rule.matches(call)]

    def ran(self, *words: str,
            when: Callable[[Call], bool] | None = None) -> Call:
        """The one call that is *words*. Fails when there is none, or more
        than one."""
        found = self.runs(*words, when=when)
        if len(found) != 1:
            raise AssertionError(
                f"{len(found)} commands were {' '.join(words) or 'that'}, "
                f"not one. What ran:\n" + self._listed(self.calls))
        return found[0]

    # -- the two places boxman starts a process from -------------------------

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stand where boxman's commands start, until *monkeypatch* undoes
        it."""
        monkeypatch.setattr(boxman_shell, "_run", self._shell_run)
        monkeypatch.setattr(subprocess, "run", self._subprocess_run)

    def verify(self) -> None:
        """Fail if a command ran that no answer was given for, or that its
        answer refused, in case the failure it raised then did not reach the
        test."""
        if self.unexpected:
            pytest.fail(self._refusal(self.unexpected), pytrace=False)

    def _shell_run(self, command: str, **kwargs: Any) -> invoke.runners.Result:
        """In place of ``boxman.utils.shell._run``."""
        answer = self._answer(
            self._call(command, self._words(command), "shell", kwargs))
        result = invoke.runners.Result(
            stdout=_as_invoke_reads(answer.stdout, kwargs),
            stderr=_as_invoke_reads(answer.stderr, kwargs),
            exited=answer.code, command=command)
        if answer.code != 0 and not kwargs.get("warn"):
            raise invoke.exceptions.UnexpectedExit(result)
        return result

    def _subprocess_run(self, *popenargs: Any, **kwargs: Any
                        ) -> subprocess.CompletedProcess:
        """In place of ``subprocess.run``, for the calls boxman makes. Any
        other caller's goes to the real one."""
        frame = sys._getframe(1)
        while frame is not None and frame.f_globals.get(
                "__name__") == "subprocess":
            frame = frame.f_back
        caller = frame.f_globals.get("__name__", "") if frame else ""
        if caller != "boxman" and not caller.startswith("boxman."):
            return self._real_subprocess_run(*popenargs, **kwargs)

        args = popenargs[0] if popenargs else kwargs.pop("args")
        through_a_shell = bool(kwargs.get("shell"))
        if isinstance(args, (str, bytes, os.PathLike)):
            command = os.fsdecode(args)
            # as subprocess takes it: a command line for a shell, and with
            # no shell the name of a program, blanks and all
            argv = self._words(command) if through_a_shell else [command]
        else:
            argv = [os.fsdecode(word) for word in args]
            if through_a_shell:
                # the shell's command line is the first; the rest are its own
                command = argv[0] if argv else ""
                argv = self._words(command)
            else:
                command = shlex.join(argv)
        answer = self._answer(self._call(command, argv, "subprocess", kwargs))

        captured = bool(kwargs.get("capture_output"))

        def stream(name: str, printed: str | bytes) -> str | bytes | None:
            if not captured and kwargs.get(name) != subprocess.PIPE:
                return None
            return _as_subprocess_reads(printed, kwargs)

        stdout, stderr = (stream("stdout", answer.stdout),
                          stream("stderr", answer.stderr))
        if answer.code != 0 and kwargs.get("check"):
            raise subprocess.CalledProcessError(
                answer.code, args, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(args, answer.code, stdout, stderr)

    # -- the dispatch --------------------------------------------------------

    @staticmethod
    def _words(command: str) -> list[str]:
        try:
            return shlex.split(command)
        except ValueError:
            return command.split()

    def _call(self, command: str, argv: list[str], via: str,
              kwargs: dict[str, Any]) -> Call:
        simple, wrappers = _parse(argv)
        return Call(command, simple[0] if simple else [], simple, wrappers,
                    via, dict(kwargs))

    def _answer(self, call: Call) -> Answer:
        with self._lock:
            self.calls.append(call)
            rule = max((rule for rule in self._rules if rule.matches(call)),
                       key=lambda rule: (rule.weight, self._rules.index(rule)),
                       default=None)
            if rule is None:
                self.unexpected.append(call)
        if rule is None:
            pytest.fail(self._refusal([call]))
        call.argv = rule.command_of(call) or call.argv
        try:
            if rule.raises is not None:
                raise rule.raises
            outcome = None if rule.does is None else rule.does(call)
        except REFUSALS as refusal:
            # kept for verify(): what ran the command may catch it
            with self._lock:
                call.refused = refusal
                self.unexpected.append(call)
            raise
        if outcome is None:
            return rule.answer
        if isinstance(outcome, (str, bytes)):
            return Answer(stdout=outcome)
        if isinstance(outcome, Answer):
            return outcome
        raise TypeError(
            f"what on({rule}) does returned {outcome!r}: it returns None, "
            f"what the command prints, or an Answer")

    def _refusal(self, calls: list[Call]) -> str:
        unanswered = [call for call in calls if call.refused is None]
        refused = [call for call in calls if call.refused is not None]
        said = []
        if unanswered:
            known = sorted({str(rule) for rule in self._rules})
            said.append(
                "boxman ran a command this test gave no answer for. It was "
                "not run, and the fake shell does not answer for it as if it "
                "had worked:\n" + self._listed(unanswered)
                + "\nAnswers were given for: "
                + ("; ".join(known) or "nothing")
                + ".\nGive its answer with fake_shell.on(...), by the "
                "program and words of its argv.")
        if refused:
            said.append(
                "boxman ran a command that this test's own answer for it "
                "refused. It was not run. The refusal was raised where the "
                "command was run and did not fail the test, so what ran the "
                "command caught it:\n" + self._listed(refused))
        return "\n\n".join(said)

    @staticmethod
    def _listed(calls: list[Call]) -> str:
        lines = []
        for call in calls:
            inside = f"   [in: {', '.join(call.wrappers)}]" if call.wrappers else ""
            lines.append(f"    {call.command}{inside}")
            if (call.via == "subprocess" and call.argv == [call.command]
                    and len(call.command.split()) > 1):
                lines.append("        (one string and no shell=True: subprocess "
                             "takes all of it for the program's name)")
            if call.refused is not None:
                why = type(call.refused).__name__
                if str(call.refused):
                    why += f": {call.refused}"
                lines += [f"        {line}" for line in why.splitlines()]
        return "\n".join(lines) or "    (nothing)"


@pytest.fixture
def fake_shell(request: pytest.FixtureRequest,
               monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeShell]:
    """
    The commands boxman runs, answered by the test: see
    :mod:`fakes.shell`. A command the test gave no answer for fails it, and
    so does one that its answer refused.
    """
    shell = FakeShell()
    shell.install(monkeypatch)
    yield shell
    # a test the refusal has already failed is not failed a second time
    if not request.node.stash.get(CALL_FAILED, False):
        shell.verify()
