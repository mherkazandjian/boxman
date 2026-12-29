"""
Unit tests for boxman.utils.shell.

Pins the critical invariant: every call to :func:`boxman.utils.shell.run`
passes ``in_stream=False`` unless the caller explicitly overrides it.
A regression on this would re-introduce the pytest stdin-capture
deadlock / ``OSError: reading from stdin while output is captured`` that
Phase 2.8's follow-up fixed.
"""

from __future__ import annotations

import contextlib
import os
from unittest.mock import MagicMock, patch

import pytest

from boxman.utils.shell import run as shell_run

pytestmark = pytest.mark.unit


class TestInStreamDefault:

    def test_in_stream_defaults_to_false(self):
        with patch("boxman.utils.shell.invoke.run") as mock_run:
            mock_run.return_value = MagicMock()
            shell_run("echo hi")
        _args, kwargs = mock_run.call_args
        assert kwargs["in_stream"] is False

    def test_caller_can_override_in_stream(self):
        with patch("boxman.utils.shell.invoke.run") as mock_run:
            mock_run.return_value = MagicMock()
            shell_run("echo hi", in_stream=None)
        _args, kwargs = mock_run.call_args
        assert kwargs["in_stream"] is None

    def test_other_kwargs_passed_through(self):
        with patch("boxman.utils.shell.invoke.run") as mock_run:
            mock_run.return_value = MagicMock()
            shell_run("echo hi", hide=True, warn=True, timeout=30)
        _args, kwargs = mock_run.call_args
        assert kwargs["hide"] is True
        assert kwargs["warn"] is True
        assert kwargs["timeout"] == 30
        assert kwargs["in_stream"] is False

    def test_command_passed_positionally(self):
        with patch("boxman.utils.shell.invoke.run") as mock_run:
            mock_run.return_value = MagicMock()
            shell_run("virsh list")
        args, _kwargs = mock_run.call_args
        assert args[0] == "virsh list"

    def test_returns_invoke_result(self):
        sentinel = object()
        with patch("boxman.utils.shell.invoke.run", return_value=sentinel):
            assert shell_run("echo x") is sentinel


class TestCompatibleUnderPytestCapture:
    """
    Sanity: calling shell_run() inside pytest's default capture mode
    must not raise. Before the wrapper, this would explode with
    ``OSError: pytest: reading from stdin while output is captured!``.
    """

    def test_does_not_raise_under_capture(self):
        # Run a no-op command; relies on /bin/true being universally present.
        result = shell_run("true")
        assert result.ok


class TestInvokesOwnConfigFilesAreNotRead:
    """
    invoke reads ``/etc/invoke.yaml`` and ``~/.invoke.yaml`` into every
    config it builds unless told not to. boxman's commands must behave the
    same on every machine: a ``run.warn: true`` there made a failing command
    return instead of raising, so every step that counts on the raise went on
    as if the command had worked.
    """

    @pytest.fixture
    def a_user_invoke_yaml_that_warns(self, tmp_path, monkeypatch):
        (tmp_path / ".invoke.yaml").write_text("run:\n  warn: true\n")
        monkeypatch.setenv("HOME", str(tmp_path))

    @pytest.mark.parametrize("entry", ["run", "run_stoppable"])
    def test_a_failing_command_still_raises(self, entry,
                                            a_user_invoke_yaml_that_warns):
        import invoke

        from boxman.utils import shell

        with pytest.raises(invoke.exceptions.UnexpectedExit):
            getattr(shell, entry)("false", hide=True)

    def test_neither_the_system_nor_the_user_file_is_loaded(self):
        import invoke

        with patch.object(invoke.Config, "load_base_conf_files") as load:
            assert shell_run("true", hide=True).ok
        load.assert_not_called()


class TestCommandsMigrationStatic:
    """
    Guard against anyone re-introducing a raw ``invoke.run(`` call in
    source modules that used to use it. The wrapper exists so the whole
    library is test-framework-safe; a fresh raw call would silently
    re-break capture-mode tests.
    """

    def test_no_raw_invoke_run_in_src(self):
        import pathlib
        src_root = pathlib.Path(__file__).resolve().parent.parent / "src"
        offenders: list[str] = []
        for py in src_root.rglob("*.py"):
            # The wrapper itself is the only allowed home of invoke.run(
            if py.name == "shell.py" and py.parent.name == "utils":
                continue
            text = py.read_text()
            if "invoke.run(" in text:
                offenders.append(str(py.relative_to(src_root)))
        assert not offenders, (
            "these modules still call invoke.run() directly — route them "
            f"through boxman.utils.shell.run: {offenders}"
        )

    def test_the_runner_never_asks_popen_about_its_command(self):
        """``Popen.poll()`` takes a lock to look, and so do ``wait()``,
        ``communicate()`` and ``send_signal()``: a KeyboardInterrupt could
        leave it held, and every look after that said the command was still
        running, 17 seconds of a stop. invoke's own ``process_is_finished``
        asks ``poll()``. The runner asks the kernel, and needs only these
        two of the Popen."""
        import ast
        import inspect

        from boxman.utils import shell

        offenders = []
        for node in ast.walk(ast.parse(inspect.getsource(shell))):
            if not isinstance(node, ast.Attribute):
                continue
            of = node.value
            of_the_popen = (isinstance(of, ast.Attribute) and of.attr == "process"
                            and node.attr not in ("pid", "returncode"))
            of_invoke = (isinstance(of, ast.Call) and getattr(of.func, "id", None) == "super"
                         and node.attr == "process_is_finished")
            if node.attr == "poll" or of_the_popen or of_invoke:
                offenders.append(f"shell.py:{node.lineno}: {ast.unparse(node)}")
        assert not offenders, offenders


#: a program that, on SIGINT, exits 3 rather than dying of it, so that only
#: the runner can tell boxman it was a Ctrl-C. It says it is up by writing
#: its PID to the file named first; that its SIGINT handler began, by
#: creating the same name with ``.stopping`` added, and a line in
#: ``.sigints`` for each SIGINT; and, a second later, that it is done, with
#: ``.sigint``: the runner must wait for that before boxman cleans up
_TRAPS_SIGINT = (
    "import os, pathlib, signal, sys, time\n"
    "up = pathlib.Path(sys.argv[1])\n"
    "def stop(*_):\n"
    "    with open(str(up) + '.sigints', 'a') as sigints:\n"
    "        sigints.write('SIGINT\\n')\n"
    "    up.with_name(up.name + '.stopping').touch()\n"
    "    time.sleep(1)\n"
    "    up.with_name(up.name + '.sigint').touch()\n"
    "    sys.exit(3)\n"
    "signal.signal(signal.SIGINT, stop)\n"
    "up.with_name(up.name + '.tmp').write_text(str(os.getpid()))\n"
    "up.with_name(up.name + '.tmp').replace(up)\n"
    "time.sleep(60)\n"
)

#: a program that ignores SIGINT altogether; it says it is up as above
_IGNORES_SIGINT = (
    "import os, pathlib, signal, sys, time\n"
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "up = pathlib.Path(sys.argv[1])\n"
    "up.with_name(up.name + '.tmp').write_text(str(os.getpid()))\n"
    "up.with_name(up.name + '.tmp').replace(up)\n"
    "time.sleep(60)\n"
)

#: one that ignores SIGTERM as well, as only a SIGKILL ends it
_IGNORES_SIGINT_AND_SIGTERM = _IGNORES_SIGINT.replace(
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n",
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n")

#: a program that, on SIGINT, leaves a process behind and ends: a ``sleep``
#: in its group that is not below it, being the child of a child that has
#: ended, and that takes SIGINT as any program does. It ends once that
#: process is up, its PID in the file named first with ``-left`` added
_LEAVES_A_PROCESS_BEHIND = (
    "import os, pathlib, signal, sys, time\n"
    "up = pathlib.Path(sys.argv[1])\n"
    "left = up.with_name(up.name + '-left')\n"
    "def stop(*_):\n"
    "    # none reaches the process left before SIGINT is at its default there\n"
    "    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})\n"
    "    if not os.fork():\n"
    "        signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
    "        if not os.fork():\n"
    "            left.with_name(left.name + '.tmp').write_text(str(os.getpid()))\n"
    "            left.with_name(left.name + '.tmp').replace(left)\n"
    "            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})\n"
    "            os.execv('/bin/sleep', ['sleep', '60'])\n"
    "        os._exit(0)\n"
    "    os.wait()\n"
    "    deadline = time.monotonic() + 20\n"
    "    while not left.exists() and time.monotonic() < deadline:\n"
    "        time.sleep(0.01)\n"
    "    os._exit(3)\n"
    "signal.signal(signal.SIGINT, stop)\n"
    "up.with_name(up.name + '.tmp').write_text(str(os.getpid()))\n"
    "up.with_name(up.name + '.tmp').replace(up)\n"
    "time.sleep(60)\n"
)

#: a program that, on SIGINT, starts a process below it, which holds none of
#: its output, and ends once that process has had a SIGINT of its own. The
#: process below says it is up with its PID in the file named first with
#: ``-below`` added, and takes its SIGINT as _TRAPS_SIGINT does: that name
#: with ``.stopping``, and, a second later, with ``.sigint``
_HANDS_OVER_ON_SIGINT = (
    "import os, pathlib, signal, sys, time\n"
    "up = pathlib.Path(sys.argv[1])\n"
    "below = up.with_name(up.name + '-below')\n"
    "def stop_below(*_):\n"
    "    below.with_name(below.name + '.stopping').touch()\n"
    "    time.sleep(1)\n"
    "    below.with_name(below.name + '.sigint').touch()\n"
    "    os._exit(3)\n"
    "def stop(*_):\n"
    "    # none reaches the process below before it has its own handler\n"
    "    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})\n"
    "    if not os.fork():\n"
    "        null = os.open(os.devnull, os.O_RDWR)\n"
    "        for stream in (0, 1, 2):\n"
    "            os.dup2(null, stream)\n"
    "        signal.signal(signal.SIGINT, stop_below)\n"
    "        below.with_name(below.name + '.tmp').write_text(str(os.getpid()))\n"
    "        below.with_name(below.name + '.tmp').replace(below)\n"
    "        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})\n"
    "        time.sleep(60)\n"
    "        os._exit(0)\n"
    "    deadline = time.monotonic() + 20\n"
    "    while (not below.with_name(below.name + '.stopping').exists()\n"
    "           and time.monotonic() < deadline):\n"
    "        time.sleep(0.01)\n"
    "    os._exit(3)\n"
    "signal.signal(signal.SIGINT, stop)\n"
    "up.with_name(up.name + '.tmp').write_text(str(os.getpid()))\n"
    "up.with_name(up.name + '.tmp').replace(up)\n"
    "time.sleep(60)\n"
)


def _program(source: str, up) -> str:
    """The command line that runs the program *source*, up at *up*."""
    import shlex
    import sys
    return " ".join(shlex.quote(part) for part in (sys.executable, "-c", source, str(up)))


def _running(up) -> bool:
    """Whether the program that wrote its PID to *up* is still there."""
    from pathlib import Path
    try:
        stat = Path(f"/proc/{int(up.read_text())}/stat").read_text()
    except (OSError, ValueError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


@pytest.fixture
def no_leftovers(tmp_path):
    """Kill whatever program of this test is still running at its end: one
    a failing run left behind would otherwise sleep on for a minute."""
    import os
    import signal
    from pathlib import Path
    yield
    for up in tmp_path.glob("up*"):
        if "." in up.name or not _running(up):
            continue
        pid = int(up.read_text())
        try:
            ours = str(tmp_path).encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
            if ours:
                os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


#: a child that runs a command with run_stoppable, or with run under
#: RUN=run, and says how that ended. With a second argument, invoke is held
#: up between starting the command and waiting for it, the command's PID is
#: written to that file, and the child says whether the command is still
#: there when the interrupt reaches it. With INJECT=<runner step>:<n>, the
#: n-th call of that step once the runner is stopping the command first
#: creates the file INJECT_MARKER names and pauses, so that a SIGINT lands
#: inside it. STOP_TIMEOUT and TERM_TIMEOUT shorten the runner's graces.
#: With IN_POPEN=before-exec or after-exec, invoke is held up inside
#: ``Popen`` instead, before invoke has the command: in the forked child
#: before it execs the command, or in boxman once it has. The PID goes to
#: the same file, and the hold lasts until the file IN_POPEN_GO names
#: appears
_RUN_IN_A_CHILD = """
import os, subprocess, sys, time
from boxman.utils import shell
for name in ("STOP_TIMEOUT", "TERM_TIMEOUT"):
    if os.environ.get(name):
        setattr(shell._StoppingLocal, name, float(os.environ[name]))
def write_pid(pid):
    with open(sys.argv[2] + ".tmp", "w") as pid_file:
        pid_file.write(str(pid))
    os.replace(sys.argv[2] + ".tmp", sys.argv[2])
in_popen = os.environ.get("IN_POPEN")
if in_popen:
    def hold():
        deadline = time.monotonic() + 30
        while not os.path.exists(os.environ["IN_POPEN_GO"]) and time.monotonic() < deadline:
            time.sleep(0.01)
    if in_popen == "before-exec":
        real_init = subprocess.Popen.__init__
        def init(self, *args, **kwargs):
            def before_exec():
                write_pid(os.getpid())
                hold()
            real_init(self, *args, preexec_fn=before_exec, **kwargs)
        subprocess.Popen.__init__ = init
    else:
        real_execute = subprocess.Popen._execute_child
        def execute(self, *args, **kwargs):
            real_execute(self, *args, **kwargs)
            write_pid(self.pid)
            hold()
        subprocess.Popen._execute_child = execute
elif len(sys.argv) > 2:
    real = shell._StoppingLocal.create_io_threads
    def held_up(self):
        write_pid(self.process.pid)
        time.sleep(60)
        return real(self)
    shell._StoppingLocal.create_io_threads = held_up
if os.environ.get("INJECT"):
    name, nth = os.environ["INJECT"].split(":")
    stopping, calls = [], []
    real_stop, real_step = shell._StoppingLocal._stop, getattr(shell._StoppingLocal, name)
    def stop(self):
        stopping.append(True)
        return real_stop(self)
    def paused(self, *args, **kwargs):
        if stopping:
            calls.append(True)
            if len(calls) == int(nth):
                open(os.environ["INJECT_MARKER"], "w").close()
                time.sleep(5)
        return real_step(self, *args, **kwargs)
    shell._StoppingLocal._stop = stop
    setattr(shell._StoppingLocal, name, paused)
run = shell.run if os.environ.get("RUN") == "run" else shell.run_stoppable
try:
    result = run(sys.argv[1], hide=True, warn=os.environ.get("WARN") != "no")
    print("RETURNED", result.exited, flush=True)
except KeyboardInterrupt:
    if len(sys.argv) > 2:
        try:
            os.kill(int(open(sys.argv[2]).read()), 0)
            print("STOPPED LIVE", flush=True)
        except ProcessLookupError:
            print("STOPPED GONE", flush=True)
    else:
        print("STOPPED", flush=True)
"""

#: a child that runs a command, then a next step, as boxman does: unless
#: the run raises, it creates the file named second
_GOES_ON_AFTER_A_RUN = """
import sys
from boxman.utils import shell
shell.run(sys.argv[1], hide=True, warn=True)
open(sys.argv[2], "w").close()
"""

#: the same, with a SIGTERM, SIGHUP or SIGQUIT taken as a Ctrl-C, as
#: boxman's main() takes them
_GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS = """
import sys
from boxman.utils import shell
with shell.interrupt_on_signals():
    shell.run(sys.argv[1], hide=True, warn=True)
    open(sys.argv[2], "w").close()
"""

#: a child that retries a command on any error, as ssh-copy-id's attempts
#: did: the command line has the attempt's number in place of {attempt}
_RETRIES_ON_ANY_ERROR = """
import sys
from boxman.utils import shell
for attempt in (1, 2, 3):
    try:
        shell.run(sys.argv[1].format(attempt=attempt), hide=True)
    except Exception:
        continue
    break
"""


#: what each child does first: take SIGINT as Python sets it up when it
#: starts with SIGINT not ignored. A test run started in the background of a
#: script has SIGINT ignored, and so would every child, which then never
#: had a KeyboardInterrupt to stop on
_SIGINT_AS_PYTHON_SETS_IT = (
    "import signal\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
)

#: what a child with a terminal does next: make the pty on its stdin the
#: controlling terminal of the session it leads
_THE_PTY_AS_ITS_TERMINAL = (
    "import fcntl, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
)


def _interrupt(tmp_path, script, args, signal_at, how="alone", env=None,
               release=None, typed=None, terminal=None, timings=None):
    """Run the child *script* with *args*, and interrupt it at each point
    in *signal_at*: once the file there, or every file of a tuple there, has
    appeared, or, for a number, that many seconds on; a callable there is
    called with the child instead. Return what it printed, and how it
    exited.

    *how*, the same for every point or a list with one for each: ``alone``,
    a SIGINT to its Python alone; ``group``, to its whole process group, the
    command's too unless that has a session of its own; ``terminal``, a
    Ctrl-C typed at the pty that is its controlling terminal, which signals
    the terminal's foreground group; ``sigterm``, a SIGTERM to its Python
    alone; or (``alone`` or ``group``, a signal). *terminal*: whether it has
    such a pty, by default whether a Ctrl-C is typed at one. *typed* is
    typed at that terminal first. *timings*, a dict, gets the time of the
    first interrupt, ``first``, and of the child's end, ``ended``.

    After the last interrupt, the file *release* is created, to let a run
    held up inside ``Popen`` go on: once the child has ended, as it does
    when the interrupt goes straight through, or a couple of seconds on,
    as the runner holds it back until ``Popen`` has returned."""
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    points = [when for when in signal_at
              if not isinstance(when, (int, float)) and not callable(when)]
    hows = list(how) if isinstance(how, list) else [how] * len(points)
    if terminal is None:
        terminal = "terminal" in hows
    timings = {} if timings is None else timings
    env = dict(env or os.environ,
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    master = slave = None
    preamble = _SIGINT_AS_PYTHON_SETS_IT
    if terminal:
        master, slave = os.openpty()
        preamble += _THE_PTY_AS_ITS_TERMINAL
    child = subprocess.Popen(
        [sys.executable, "-c", preamble + script, *map(str, args)],
        env=env, stdin=slave,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True)
    if slave is not None:
        os.close(slave)
    try:
        if typed:
            os.write(master, typed)
        for when in signal_at:
            if isinstance(when, (int, float)):
                time.sleep(when)
                continue
            if callable(when):
                when(child)
                continue
            files = when if isinstance(when, tuple) else (when,)
            deadline = time.monotonic() + 30
            while not all(path.exists() for path in files):
                # its stderr only once it has ended: a read would wait for that
                assert child.poll() is None and time.monotonic() < deadline, \
                    child.stderr.read() if child.poll() is not None else "not there in time"
                time.sleep(0.05)
            where = hows.pop(0)
            timings.setdefault("first", time.monotonic())
            if where == "terminal":
                os.write(master, b"\x03")
                continue
            if where == "sigterm":
                where = ("alone", signal.SIGTERM)
            elif isinstance(where, str):
                where = (where, signal.SIGINT)
            if where[0] == "group":
                os.killpg(child.pid, where[1])
            else:
                os.kill(child.pid, where[1])
        if release:
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            release.touch()
        out, err = child.communicate(timeout=30)
        timings["ended"] = time.monotonic()
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        if master is not None:
            os.close(master)
    return out, err, child.returncode


@pytest.mark.usefixtures("no_leftovers")
class TestRunStoppable:
    """
    invoke answers a Ctrl-C by writing ``\\x03`` to the command's stdin and
    waiting on, so a command that does not read its stdin rode out a
    SIGINT sent to boxman alone (#227 review). ``run_stoppable`` signals
    the command and raises the KeyboardInterrupt once it has ended.
    """

    def test_does_not_raise_under_capture(self):
        from boxman.utils.shell import run_stoppable
        assert run_stoppable("true").ok

    def test_leaves_the_sigint_handler_as_it_found_it(self):
        """The runner swaps it while ``Popen`` starts the command (#278)."""
        import signal

        from boxman.utils.shell import run_stoppable

        before = signal.getsignal(signal.SIGINT)
        assert run_stoppable("true").ok
        assert signal.getsignal(signal.SIGINT) is before

    def test_runs_on_a_thread_other_than_the_main_one(self):
        """Only the main thread may set a SIGINT handler: elsewhere, the
        runner leaves it alone rather than fail (#278)."""
        import threading

        from boxman.utils.shell import run_stoppable

        results = []
        thread = threading.Thread(target=lambda: results.append(run_stoppable("true").ok))
        thread.start()
        thread.join(30)
        assert results == [True]

    @pytest.mark.parametrize("ignored", [False, True], ids=["handled", "ignored"])
    def test_the_command_takes_sigint_as_boxman_did(self, ignored):
        """Blocked and ignored just as in boxman: holding a SIGINT back
        while the command starts (#278) must not change how the command
        takes one, or the SIGINT that stops it would not reach it. Blocking
        it there would leave it blocked in the command."""
        import signal
        from pathlib import Path

        from boxman.utils.shell import run_stoppable

        def sigint_in(status):
            return {line.split(":")[0]: bool(int(line.split()[1], 16) >> (signal.SIGINT - 1) & 1)
                    for line in status.splitlines() if line.startswith(("SigBlk:", "SigIgn:"))}

        previous = signal.signal(
            signal.SIGINT, signal.SIG_IGN if ignored else signal.default_int_handler)
        try:
            boxman = sigint_in(Path("/proc/self/status").read_text())
            out = run_stoppable("grep -E '^Sig(Blk|Ign):' /proc/self/status", hide=True).stdout
        finally:
            signal.signal(signal.SIGINT, previous)
        assert boxman["SigIgn"] is ignored
        assert sigint_in(out) == boxman

    def _sigint_boxman_alone(self, tmp_path, signal_at, held_up=None, env=None,
                             program=_TRAPS_SIGINT, release=None):
        """Run the program with run_stoppable in a child, and SIGINT the
        child's Python alone at each point in *signal_at* (see
        :func:`_interrupt`).

        A held-up run's PID file appears as soon as the command is started,
        when it may not have set up its SIGINT handler yet: a SIGINT then
        ends it there and then, so a point that needs that handler to run
        waits for the command to be up too (#258)."""
        return _interrupt(
            tmp_path, _RUN_IN_A_CHILD,
            [_program(program, tmp_path / "up"), *([held_up] if held_up else [])],
            signal_at, env=env, release=release)

    @pytest.mark.parametrize("warn", [True, False], ids=["warn", "no-warn"])
    @pytest.mark.parametrize("bash_env", [None, "trap : EXIT\n"], ids=["plain", "exit-trap"])
    def test_a_sigint_to_boxman_alone_stops_the_command_and_is_raised(
            self, bash_env, warn, tmp_path):
        """With an EXIT trap from ``BASH_ENV`` to run afterwards, bash does
        not replace itself with the program, and a SIGINT to bash alone
        left the program running (#227 review). Without ``warn``, the
        program's exit 3 is a KeyboardInterrupt too, not an UnexpectedExit."""
        import os

        env = dict(os.environ, WARN="yes" if warn else "no")
        if bash_env:
            (tmp_path / "bash_env").write_text(bash_env)
            env["BASH_ENV"] = str(tmp_path / "bash_env")
        out, err, code = self._sigint_boxman_alone(tmp_path, [tmp_path / "up"], env=env)
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert (tmp_path / "up.sigint").exists()

    def test_a_sigint_before_invoke_waits_stops_the_command(self, tmp_path):
        """invoke passes on only a KeyboardInterrupt that comes while it
        waits; one between starting the command and waiting for it left the
        command running on its own (#227 review)."""
        import os

        pid_file = tmp_path / "pid"
        # once invoke is held up and the command is up: a SIGINT before the
        # command had set up its handler ended it there and then, and
        # up.sigint never came (#258)
        out, err, code = self._sigint_boxman_alone(
            tmp_path, [(pid_file, tmp_path / "up")], held_up=pid_file)
        # gone by the time the interrupt reached the caller, stopped by its
        # SIGINT rather than killed, and not running on without boxman
        assert (out.split(), code) == (["STOPPED", "GONE"], 0), err
        assert (tmp_path / "up.sigint").exists()
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    @pytest.mark.parametrize("in_popen", ["before-exec", "after-exec"],
                             ids=["before-its-exec", "after-its-exec"])
    def test_a_sigint_before_popen_returns_stops_the_command(self, in_popen, tmp_path):
        """invoke has the command only once ``Popen`` returns. A SIGINT that
        came before, while the forked child had still to exec the command or
        once it had, found no command to stop: the KeyboardInterrupt reached
        the caller, and the command ran on without boxman (#278)."""
        import os

        pid_file, go = tmp_path / "pid", tmp_path / "go"
        env = dict(os.environ, IN_POPEN=in_popen, IN_POPEN_GO=str(go))
        # held before its exec, the command cannot be up yet; held after it,
        # the SIGINT waits for it to be up, as above (#258)
        signal_at = [pid_file] if in_popen == "before-exec" else [(pid_file, tmp_path / "up")]
        out, err, code = self._sigint_boxman_alone(
            tmp_path, signal_at, held_up=pid_file, env=env, release=go)
        assert (out.split(), code) == (["STOPPED", "GONE"], 0), err
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        if in_popen == "after-exec":
            # up before its SIGINT, so stopped by it rather than killed
            assert (tmp_path / "up.sigint").exists()

    @pytest.mark.parametrize(("inject", "escalated", "killed"), [
        # the SIGINT step: another SIGINT at its very start, or in the
        # SIGINT it sends, skips it; one in its wait, once the command's
        # handler has begun, ends that. Either way the command is sent
        # SIGTERM then, and dies of it before its handler is done
        ("_ended:1", False, True),
        ("_signal:1", False, True),
        (None, True, True),
        # the SIGTERM, after another SIGINT ended the SIGINT's wait (the
        # handler may be done by then: this pauses for a while)
        ("_signal:2", True, None),
    ], ids=["at-the-first-check", "at-the-sigint", "at-the-graceful-wait", "at-the-sigterm"])
    def test_another_sigint_while_it_stops_still_waits_for_it(
            self, inject, escalated, killed, tmp_path):
        """A further Ctrl-C at any step of stopping the command used to be
        able to cut it short: the interrupt reached the caller with the
        command still running, or dead and not reaped (#227 review). Now
        the stop moves on to its next step at once, and still waits."""
        import os

        pid_file, marker = tmp_path / "pid", tmp_path / "inject"
        env = dict(os.environ, INJECT=inject or "", INJECT_MARKER=str(marker))
        # the first SIGINT once invoke is held up and the command is up: one
        # before the command had set up its handler ended it there and then,
        # and up.stopping never came (#258)
        signal_at = [(pid_file, tmp_path / "up")]
        if escalated:
            # a second SIGINT once the command is in its SIGINT handler
            signal_at.append(tmp_path / "up.stopping")
        if inject:
            signal_at.append(marker)
        out, err, code = self._sigint_boxman_alone(
            tmp_path, signal_at, held_up=pid_file, env=env)
        assert (out.split(), code) == (["STOPPED", "GONE"], 0), err
        if killed:
            assert not (tmp_path / "up.sigint").exists()

    @pytest.mark.parametrize("inject", ["_signal:3", "_reap:1"],
                             ids=["at-the-kill", "at-the-last-wait"])
    def test_another_sigint_while_it_is_killed_still_waits_for_it(self, inject, tmp_path):
        """The SIGKILL, and the wait for it, reached by a command that
        ignores both its SIGINT and its SIGTERM."""
        import os

        pid_file, marker = tmp_path / "pid", tmp_path / "inject"
        env = dict(os.environ, INJECT=inject, INJECT_MARKER=str(marker),
                   STOP_TIMEOUT="0.5", TERM_TIMEOUT="0.5")
        out, err, code = self._sigint_boxman_alone(
            tmp_path, [(pid_file, tmp_path / "up"), marker], held_up=pid_file, env=env,
            program=_IGNORES_SIGINT_AND_SIGTERM)
        assert (out.split(), code) == (["STOPPED", "GONE"], 0), err

    def test_a_command_that_ignores_its_sigint_is_killed_after_the_grace(self, tmp_path):
        """invoke waits on, without a limit, after it passes a Ctrl-C on:
        a command that ignores its SIGINT held boxman up indefinitely
        (#244 review). The runner's grace and kill apply there too."""
        import os

        env = dict(os.environ, STOP_TIMEOUT="1")
        out, err, code = self._sigint_boxman_alone(
            tmp_path, [tmp_path / "up"], env=env, program=_IGNORES_SIGINT)
        assert (out.split(), code) == (["STOPPED"], 0), err


@pytest.mark.usefixtures("no_leftovers")
class TestRunStopsEveryCommand:
    """
    ``run`` was invoke's stock runner, which answers a Ctrl-C by writing
    ``\\x03`` to the command's stdin and waiting on: virsh, qemu-img,
    virt-install, ssh-copy-id and the rest rode it out, or ended on their
    own, and boxman went on to its next step and exited 0 (#294). It takes
    compound commands, which ``run_stoppable``'s ``exec`` does not suit:
    with no terminal, the command gets a process group of its own, and the
    group is signalled; with one, it stays in boxman's, which the
    terminal's Ctrl-C reaches.
    """

    @staticmethod
    def _env(**more):
        import os
        return dict(os.environ, RUN="run", **more)

    def test_a_sigint_to_boxman_alone_stops_every_process_of_a_compound_command(
            self, tmp_path):
        """The program is below the shell, which does not pass a SIGINT
        on: it has its SIGINT from the group's. Its exit 3 ends the ``&&``
        there, and the KeyboardInterrupt is raised."""
        up, after = tmp_path / "up", tmp_path / "after"
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD, [f"{_program(_TRAPS_SIGINT, up)} && touch {after}"],
            [up], env=self._env())
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert (tmp_path / "up.sigint").exists()
        assert not after.exists()

    @pytest.mark.parametrize("program", [_IGNORES_SIGINT, _IGNORES_SIGINT_AND_SIGTERM],
                             ids=["ends-at-the-sigterm", "ends-at-the-sigkill"])
    def test_a_compound_command_that_ignores_its_sigint_is_stopped_after_the_grace(
            self, program, tmp_path):
        """SIGTERM once STOP_TIMEOUT is up, SIGKILL TERM_TIMEOUT later, both
        to the whole group: the shell's own kill left the program running."""
        up, after = tmp_path / "up", tmp_path / "after"
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD, [f"{_program(program, up)} && touch {after}"],
            [up], env=self._env(STOP_TIMEOUT="1", TERM_TIMEOUT="1"))
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert not _running(up)
        assert not after.exists()

    def test_a_cleanup_the_commands_own_handler_starts_is_left_to_finish(self, tmp_path):
        """A command whose handler of the SIGINT starts a cleanup of its own
        (a shell's ``trap ... INT``): that process, forked after the stop
        began, is not sent the SIGINT too, which would cut the cleanup short
        (#309 review)."""
        import os

        up, cleaned = tmp_path / "up", tmp_path / "cleaned"
        command = (f"trap 'sh -c \"sleep 1; touch {cleaned}\"' INT; "
                   f"{_program(_TRAPS_SIGINT, up)}")
        out, err, code = _interrupt(tmp_path, _RUN_IN_A_CHILD, [command], [up],
                                    env=dict(os.environ, RUN="run"))
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert cleaned.exists()

    def test_an_interrupted_boxman_exits_by_sigint_and_takes_no_next_step(self, tmp_path):
        """The run returned the stopped command's result, and boxman went on
        with its next step, and exited 0. Now the KeyboardInterrupt ends
        boxman by SIGINT, which a shell reports as exit 130."""
        import signal

        up, next_step = tmp_path / "up", tmp_path / "next-step"
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN, [_program(_TRAPS_SIGINT, up), next_step], [up])
        assert code == -signal.SIGINT, err
        assert (tmp_path / "up.sigint").exists()
        assert not next_step.exists()

    def test_an_except_exception_around_it_lets_a_ctrl_c_through(self, tmp_path):
        """A Ctrl-C reached the program with the rest of the group, and its
        exit 3 came back as an UnexpectedExit, which a caller retrying on
        any error took for a failed attempt: ``up`` ran on to its next
        ssh-copy-id (#294). A KeyboardInterrupt is not an Exception."""
        import signal

        out, err, code = _interrupt(
            tmp_path, _RETRIES_ON_ANY_ERROR, [_program(_TRAPS_SIGINT, tmp_path / "up-{attempt}")],
            [tmp_path / "up-1"], how="group")
        assert code == -signal.SIGINT, err
        assert (tmp_path / "up-1.sigint").exists()
        assert not (tmp_path / "up-2").exists()

    def test_a_sigterm_stops_the_command_as_a_ctrl_c_does(self, tmp_path):
        """In a session of its own, the command no longer has a SIGTERM sent
        to boxman's group, and a SIGTERM ended boxman there and then: under
        ``interrupt_on_signals``, as boxman's ``main()`` runs, boxman stops
        the command first."""
        import signal

        up, next_step = tmp_path / "up", tmp_path / "next-step"
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS,
            [_program(_TRAPS_SIGINT, up), next_step], [up], how="sigterm")
        assert code == -signal.SIGINT, err
        assert (tmp_path / "up.sigint").exists()
        assert not next_step.exists()

    def test_a_ctrl_c_at_the_terminal_stops_a_compound_command_and_is_raised(self, tmp_path):
        """With a terminal, the command shares boxman's group, and has the
        terminal's SIGINT itself: only that one, as a second could cut its
        handler short."""
        up, after = tmp_path / "up", tmp_path / "after"
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD, [f"{_program(_TRAPS_SIGINT, up)} && touch {after}"],
            [up], how="terminal", env=self._env())
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert (tmp_path / "up.sigints").read_text().splitlines() == ["SIGINT"]
        assert (tmp_path / "up.sigint").exists()
        assert not after.exists()

    def test_a_command_that_ignores_the_terminals_ctrl_c_is_stopped_after_the_grace(
            self, tmp_path):
        """The SIGTERM and SIGKILL go to the shell and every process below
        it, and the program is waited for, and killed, after the SIGTERM has
        ended the shell above it."""
        up, after = tmp_path / "up", tmp_path / "after"
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD,
            [f"{_program(_IGNORES_SIGINT_AND_SIGTERM, up)} && touch {after}"],
            [up], how="terminal", env=self._env(STOP_TIMEOUT="1", TERM_TIMEOUT="1"))
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert not _running(up)
        assert not after.exists()

    def test_a_command_can_still_prompt_on_the_terminal(self, tmp_path):
        """In a process group of its own, a command that reads from the
        terminal, as sudo asking for a password does, would be stopped
        (SIGTTIN) and hold boxman up for good."""
        answer = tmp_path / "answer"
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD, [f"read reply < /dev/tty && echo $reply > {answer}"],
            [], terminal=True, env=self._env(), typed=b"yes\n")
        assert (out.split(), code) == (["RETURNED", "0"], 0), err
        assert answer.read_text() == "yes\n"


def _once(path, action):
    """A step for :func:`_interrupt`: once *path* is there, *action*, called
    with the child."""
    def step(child):
        import time
        deadline = time.monotonic() + 30
        while not path.exists():
            assert child.poll() is None and time.monotonic() < deadline, "not there in time"
            time.sleep(0.05)
        action(child)
    return step


def _gone_within(up, seconds) -> bool:
    """Whether the program that wrote its PID to *up* is gone within
    *seconds*."""
    import time
    deadline = time.monotonic() + seconds
    while _running(up) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _running(up)


def _sudo_works() -> bool:
    import subprocess
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.usefixtures("no_leftovers")
class TestTheCommandDoesNotOutliveBoxman:
    """
    Without a terminal, the command runs in a process group of its own, so
    that sudo passes boxman's signals on to it. A signal to boxman's group
    that boxman could not turn into a stop then ended boxman alone, and the
    command, which went with boxman before, ran on (#294 review). The
    guardian ends it now, once boxman has gone.
    """

    @pytest.mark.parametrize("name", ["SIGKILL", "SIGTERM"])
    def test_boxman_killed_with_its_group_takes_the_command_with_it(self, name, tmp_path):
        """A SIGKILL, which nothing can handle, or a SIGTERM to boxman used
        as a library, without the handlers ``main()`` has: the program,
        below a shell that has more to run, is sent SIGTERM by the guardian."""
        import signal

        number = getattr(signal, name)
        up = tmp_path / "up"
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN,
            [f"{_program(_TRAPS_SIGINT, up)}; true", tmp_path / "next-step"],
            [up], how=[("group", number)])
        assert code == -number, err
        assert _gone_within(up, 5)

    def test_a_sigkill_in_the_middle_of_a_stop_still_takes_the_command(self, tmp_path):
        """A Ctrl-C began the stop of a program that ignores its SIGINT, and
        a SIGKILL to the group came within the grace."""
        import signal

        up = tmp_path / "up"
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS,
            [f"{_program(_IGNORES_SIGINT, up)}; true", tmp_path / "next-step"],
            [up, 1, up], how=["alone", ("group", signal.SIGKILL)])
        assert code == -signal.SIGKILL, err
        assert _gone_within(up, 5)

    @pytest.mark.parametrize("name", ["SIGHUP", "SIGQUIT"])
    def test_a_sighup_or_sigquit_to_the_group_stops_the_command_as_a_ctrl_c_does(
            self, name, tmp_path):
        """Under the handlers ``main()`` has, as a SIGTERM: each ended
        boxman alone."""
        import signal

        up, next_step = tmp_path / "up", tmp_path / "next-step"
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS,
            [_program(_TRAPS_SIGINT, up), next_step], [up],
            how=[("group", getattr(signal, name))])
        assert code == -signal.SIGINT, err
        assert (tmp_path / "up.sigint").exists()
        assert not next_step.exists()


@pytest.mark.usefixtures("no_leftovers")
class TestWhatTheStopCannotEnd:
    """
    A process the stop cannot end, one sudo runs as root or one that left
    the command's group, held its output open, and invoke waited for that
    to close before boxman went on (#294 review).
    """

    def test_a_process_left_holding_the_output_does_not_hold_boxman_up(self, tmp_path):
        """The process has left for a session of its own: invoke's wait for
        the output it holds used to last until it ended."""
        import os
        import signal

        up, held = tmp_path / "up", tmp_path / "held"
        command = (f"setsid sh -c 'echo $$ > {held}; exec sleep 60' & "
                   f"{_program(_TRAPS_SIGINT, up)}")
        timings = {}
        try:
            out, err, code = _interrupt(
                tmp_path, _RUN_IN_A_CHILD, [command], [(up, held)],
                env=dict(os.environ, RUN="run"), timings=timings)
            assert (out.split(), code) == (["STOPPED"], 0), err
            assert timings["ended"] - timings["first"] < 10
        finally:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(held.read_text()), signal.SIGKILL)

    # it runs a command as root, through sudo: the integration tier's (#214)
    @pytest.mark.integration
    def test_with_a_terminal_sudo_passes_the_sigterm_on_to_its_command(self, tmp_path):
        """sudo passes on no signal from the process group of what started
        it, boxman's, which the command shares with a terminal: the SIGTERM
        never reached the command sudo ran as root, which ignores its
        SIGINT, the SIGKILL ended sudo alone, and the command held boxman up
        until it ended. The signals come from another group now."""
        import os
        import subprocess

        if not _sudo_works():
            pytest.skip("needs sudo without a password")
        up = tmp_path / "up"
        command = f"sudo -n sh -c \"trap '' INT; echo \\$\\$ > {up}; exec sleep 60\""
        try:
            out, err, code = _interrupt(
                tmp_path, _RUN_IN_A_CHILD, [command], [up], how="terminal",
                env=dict(os.environ, RUN="run", STOP_TIMEOUT="1", TERM_TIMEOUT="1"))
            assert (out.split(), code) == (["STOPPED"], 0), err
            assert _gone_within(up, 2)
        finally:
            if _running(up):
                subprocess.run(["sudo", "-n", "kill", "-KILL", up.read_text().strip()])


@pytest.mark.usefixtures("no_leftovers")
class TestAStopTheTerminalDidNotAskFor:
    """
    With a terminal, the runner took every stop for a Ctrl-C there, which
    the command has had itself, and sent it nothing for STOP_TIMEOUT; a
    stop asked for otherwise reached the command 10 s on, as a SIGTERM
    (#294 review).
    """

    def test_with_a_terminal_a_sigterm_has_the_command_sent_its_sigint_at_once(
            self, tmp_path):
        import signal

        up, next_step = tmp_path / "up", tmp_path / "next-step"
        timings = {}
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS,
            [_program(_TRAPS_SIGINT, up), next_step], [up], how="sigterm",
            terminal=True, timings=timings)
        assert code == -signal.SIGINT, err
        assert (tmp_path / "up.sigint").exists()
        assert not next_step.exists()
        assert timings["ended"] - timings["first"] < 5

    def test_a_sigterm_during_a_stop_moves_it_on(self, tmp_path):
        """A Ctrl-C began the stop of a program that ignores its SIGINT: a
        SIGTERM a second later was ignored, as all later ones were, where
        another Ctrl-C moves the stop on to the program's SIGTERM at once."""
        import signal

        up = tmp_path / "up"
        timings = {}
        out, err, code = _interrupt(
            tmp_path, _GOES_ON_AFTER_A_RUN_UNDER_STOP_SIGNALS,
            [_program(_IGNORES_SIGINT, up), tmp_path / "next-step"],
            [up, 1, up], how=["alone", "sigterm"], timings=timings)
        assert code == -signal.SIGINT, err
        assert not _running(up)
        assert timings["ended"] - timings["first"] < 6

    def test_an_ignored_sigint_stays_ignored_for_the_commands(self):
        """boxman started in the background of a script has SIGINT ignored,
        as its commands had too; the handler ``main()`` put in its place
        took that away from them."""
        import signal

        from boxman.utils.shell import interrupt_on_signals, run

        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            with interrupt_on_signals():
                assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
                out = run("grep '^SigIgn:' /proc/self/status", hide=True).stdout
        finally:
            signal.signal(signal.SIGINT, previous)
        assert int(out.split()[1], 16) >> (signal.SIGINT - 1) & 1


#: a child that scans as boxman does, on #304's pool: eight reads at once,
#: each running three commands one after another, through run, each of
#: which writes its PID to ``pid-<read>-<command>``, sleeps, and, unless
#: stopped, creates ``done-<read>-<command>``. A failed command does not end
#: its read (``warn``), as the reads of a scan do not all stop at one
_SCANS_ON_THE_POOL = """
import sys
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
marks = sys.argv[1]
def read(item):
    for command in range(3):
        shell.run(f"sh -c 'echo $$ > {marks}/pid-{item}-{command}; exec sleep 5' "
                  f"&& touch {marks}/done-{item}-{command}", hide=True, warn=True)
    return item
with shell.interrupt_on_signals():
    with InOrder(read, range(8), 8) as outcomes:
        print([outcome.result() for outcome in outcomes], flush=True)
"""


#: the same scan, with the SIGINT handed to a thread other than the main
#: one, as the kernel may hand a signal sent to the process: a thread of the
#: child's own sends it to itself once the reads' first commands are up, and
#: the child says how long after that its main thread had the
#: KeyboardInterrupt
_A_THREAD_TAKES_THE_SIGINT = """
import os, signal, sys, threading, time
marks = sys.argv[1]
sent = []
def take_it():
    first = [f"{marks}/pid-{item}-0" for item in range(8)]
    while not all(os.path.exists(path) for path in first):
        time.sleep(0.01)
    sent.append(time.monotonic())
    signal.pthread_kill(threading.get_ident(), signal.SIGINT)
threading.Thread(target=take_it, daemon=True).start()
try:
""" + "".join("    " + line + "\n" if line else "\n"
              for line in _SCANS_ON_THE_POOL.strip("\n").split("\n")) + """
except KeyboardInterrupt:
    print("STOPPED", round(time.monotonic() - sent[0], 2), flush=True)
    raise
"""


#: the same scan, where read 0's first command, the one given, is ended by a
#: SIGINT, as the terminal's Ctrl-C ends it, and the Ctrl-C reaches boxman a
#: little later, as a busy main thread takes it: read 0 creates ``died``
#: first, and the others wait for that before they start. That command is
#: run with ``warn``, or, with ``raises`` given, without: read 0 then goes on
#: after the failure it raises, as a read may
_A_READS_COMMAND_DIES_OF_SIGINT = """
import os, signal, sys, threading, time
import invoke
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
marks, dies, warn = sys.argv[1], sys.argv[2], sys.argv[3] == "warns"
def ctrl_c_reaches_boxman():
    while not os.path.exists(f"{marks}/died"):
        time.sleep(0.01)
    time.sleep(0.05)
    os.kill(os.getpid(), signal.SIGINT)
threading.Thread(target=ctrl_c_reaches_boxman, daemon=True).start()
def read(item):
    if item == 0:
        open(f"{marks}/died", "w").close()
        try:
            shell.run(dies, hide=True, warn=warn)
        except invoke.exceptions.Failure:
            pass
    else:
        while not os.path.exists(f"{marks}/died"):
            time.sleep(0.01)
    for command in range(1, 3):
        shell.run(f"sh -c 'echo $$ > {marks}/pid-{item}-{command}; exec sleep 5' "
                  f"&& touch {marks}/done-{item}-{command}", hide=True, warn=True)
    return item
with shell.interrupt_on_signals():
    with InOrder(read, range(8), 8) as outcomes:
        print([outcome.result() for outcome in outcomes], flush=True)
"""


#: a scan of two reads, read 0 running the command given, read 1 none
_A_READ_RUNS_A_COMMAND = """
import sys
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
def read(item):
    if item == 0:
        shell.run(sys.argv[1], hide=True, warn=True)
    return item
with shell.interrupt_on_signals():
    with InOrder(read, range(2), 2) as outcomes:
        print([outcome.result() for outcome in outcomes], flush=True)
"""


@pytest.mark.usefixtures("no_leftovers")
class TestCommandsOnOtherThreads:
    """
    The KeyboardInterrupt reaches the main thread alone. A scan's reads run
    their commands on #304's pool threads, which nothing stopped: without a
    terminal, in a group of their own, the commands ran to their ends, and
    the reads started more; and with one, the reads started more after the
    terminal's Ctrl-C had ended the first ones (#294 review).
    """

    @pytest.mark.parametrize("how", [("group", 2), ("group", 15), "terminal"],
                             ids=["sigint-to-the-group", "sigterm-to-the-group",
                                  "ctrl-c-at-the-terminal"])
    def test_a_stop_ends_the_commands_of_a_scan_and_starts_no_more(self, how, tmp_path):
        import signal

        marks = tmp_path / "marks"
        marks.mkdir()
        first = tuple(marks / f"pid-{item}-0" for item in range(8))
        timings = {}
        try:
            out, err, code = _interrupt(
                tmp_path, _SCANS_ON_THE_POOL, [marks], [first], how=[how], timings=timings)
            assert code == -signal.SIGINT, err
            assert timings["ended"] - timings["first"] < 4
            assert sorted(path.name for path in marks.iterdir()) == sorted(
                path.name for path in first)
            assert not [path for path in first if _running(path)]
        finally:
            for path in marks.glob("pid-*"):
                if _running(path):
                    os.kill(int(path.read_text()), signal.SIGKILL)

    @pytest.mark.parametrize("terminal", [False, True],
                             ids=["without-a-terminal", "with-a-terminal"])
    def test_a_sigint_a_reads_thread_takes_still_stops_the_scan_at_once(
            self, terminal, tmp_path):
        """The kernel may hand a signal sent to boxman to any of its
        threads, and Python handles it on the main thread alone, the next
        time that thread runs: waiting on a read's outcome without a
        timeout, it ran only once a read had ended, and the stop began
        then, after every read had started its next command (#309, a
        failure of the test above on CI). The main thread waits a slice at
        a time now. The SIGINT goes to a thread other than the main one
        here, every time."""
        import os
        import signal

        marks = tmp_path / "marks"
        marks.mkdir()
        first = [marks / f"pid-{item}-0" for item in range(8)]
        try:
            out, err, code = _interrupt(
                tmp_path, _A_THREAD_TAKES_THE_SIGINT, [marks], [], terminal=terminal)
            assert code == -signal.SIGINT, err
            stopped = out.split()
            assert stopped[:1] == ["STOPPED"] and float(stopped[1]) < 2, (out, err)
            assert sorted(path.name for path in marks.iterdir()) == sorted(
                path.name for path in first)
            assert not [path for path in first if _running(path)]
        finally:
            for path in marks.glob("pid-*"):
                if _running(path):
                    os.kill(int(path.read_text()), signal.SIGKILL)

    @pytest.mark.parametrize("how", ["alone", "terminal"],
                             ids=["sigint-to-boxman-alone", "ctrl-c-at-the-terminal"])
    def test_a_process_a_reads_command_starts_during_its_stop_is_stopped_too(
            self, how, tmp_path):
        """A read's command that started as the stop began had its SIGINT
        forwarded by the read's runner to the processes there then: one the
        shell forked after that -- the command itself, when the SIGINT
        reached the shell first, or ``b`` of ``a; b``, once ``a`` has handled
        its SIGINT -- never had it, and ran until the SIGTERM, STOP_TIMEOUT
        later (#309, a failure under load of the test above). Each that
        appears during the stop is sent the signal now.

        ``b`` is a ``sleep``, which a SIGINT ends whenever it comes, as it
        does the virsh and qemu-img of a scan. It was a Python program: the
        signal reaches ``b`` as it starts, and Python drops, now and then, a
        SIGINT that comes as it starts itself, its KeyboardInterrupt raised
        in a callback of the import system's (``Exception ignored in``). It
        then ran until the SIGTERM, and one run in 200 of this test failed."""
        import signal
        import time

        up, then = tmp_path / "up", tmp_path / "then"
        started = time.monotonic()
        out, err, code = _interrupt(
            tmp_path, _A_READ_RUNS_A_COMMAND,
            [f"{_program(_TRAPS_SIGINT, up)}; sh -c 'echo $$ > {then}; exec sleep 60'"],
            [up], how=how)
        assert code == -signal.SIGINT, (out, err)
        assert (tmp_path / "up.sigint").exists()
        assert not _running(then)
        assert time.monotonic() - started < 9

    @pytest.mark.parametrize(("dies", "how"), [("sh -c 'kill -INT $$'", "warns"),
                                               ("sh -c 'kill -INT $$' && true", "warns"),
                                               ("sh -c 'kill -INT $$'", "raises")],
                             ids=["died-of-sigint", "its-shell-exits-130", "run-without-warn"])
    def test_a_read_whose_command_the_ctrl_c_ended_starts_no_next_command(
            self, dies, how, tmp_path):
        """The terminal's Ctrl-C ended a read's command before the main
        thread's handler had begun the stop, and the read went on to its next
        command, which the Ctrl-C had not reached (#309, a failure of the
        test above under load). A read whose command died of SIGINT waits a
        moment for that stop now, and starts no next command: so does one
        whose shell reports that death, with an exit of 130, and one that
        ran the command without ``warn`` and goes on after a failure."""
        import os
        import signal
        import time

        marks = tmp_path / "marks"
        marks.mkdir()
        try:
            started = time.monotonic()
            out, err, code = _interrupt(
                tmp_path, _A_READS_COMMAND_DIES_OF_SIGINT, [marks, dies, how], [])
            assert code == -signal.SIGINT, (out, err)
            assert time.monotonic() - started < 4
            # read 0 starts no next command; another read may have started
            # one before the stop began, and it was stopped: none got to a
            # second, or to the end of any
            assert not list(marks.glob("pid-0-*"))
            assert not list(marks.glob("pid-*-2"))
            assert not list(marks.glob("done-*"))
            assert not [path for path in marks.glob("pid-*") if _running(path)]
        finally:
            for path in marks.glob("pid-*"):
                if _running(path):
                    os.kill(int(path.read_text()), signal.SIGKILL)

    def test_a_read_whose_command_exits_130_with_no_ctrl_c_goes_on(self, tmp_path):
        """An exit of 130, or a death by SIGINT, with no Ctrl-C to boxman is
        no stop: the read returns its result, and the others theirs (#311
        review: it was taken for one, and the scan stopped)."""
        out, err, code = _interrupt(tmp_path, """
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
def read(item):
    command = "sh -c 'exit 130'" if item == 0 else "sleep 0.5"
    return shell.run(command, hide=True, warn=True).exited
with shell.interrupt_on_signals():
    with InOrder(read, range(2), 2) as outcomes:
        print([outcome.result() for outcome in outcomes], flush=True)
""", [], [])
        assert (out.split(), code) == (["[130,", "0]"], 0), err

    def test_a_stop_of_reads_that_ignore_their_sigint_keeps_to_its_grace_and_its_cpu(
            self, tmp_path):
        """While a stop waits, each read's runner looks for processes of its
        command that have not had the signal: reading every process on the
        host every 20 ms, eight of them took seconds of CPU, and the stop ran
        past its grace (#311 review). Each walks its own command's tree now,
        every 100 ms."""
        marks = tmp_path / "marks"
        marks.mkdir()
        out, err, code = _interrupt(tmp_path, f"""
import os, resource, signal, sys, threading, time
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
shell._StoppingLocal.STOP_TIMEOUT = 2
marks = {str(marks)!r}
def read(item):
    shell.run(f"sh -c 'trap \\"\\" INT; touch {{marks}}/up-{{item}}; sleep 60'",
              hide=True, warn=True)
def stop():
    while len(os.listdir(marks)) < 8:
        time.sleep(0.02)
    global used, began
    used, began = resource.getrusage(resource.RUSAGE_SELF), time.monotonic()
    os.kill(os.getpid(), signal.SIGINT)
threading.Thread(target=stop, daemon=True).start()
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(8), 8) as outcomes:
            [outcome.result() for outcome in outcomes]
except KeyboardInterrupt:
    now = resource.getrusage(resource.RUSAGE_SELF)
    cpu = now.ru_utime - used.ru_utime + now.ru_stime - used.ru_stime
    print("STOPPED", round(time.monotonic() - began, 2), round(cpu, 2), flush=True)
""", [], [])
        stopped = out.split()
        assert stopped[:1] == ["STOPPED"], (out, err)
        wall, cpu = float(stopped[1]), float(stopped[2])
        # SIGTERM after the 2 s grace ends the reads (their trap is INT's)
        assert wall < 3.5, (out, err)
        assert cpu < 1.0, (out, err)

    @pytest.mark.parametrize(("how", "terminal"),
                             [("terminal", True), ("sigterm", True), ("alone", False)],
                             ids=["ctrl-c-at-the-terminal", "sigterm-with-a-terminal",
                                  "sigint-without-a-terminal"])
    def test_a_second_ctrl_c_kills_the_commands_the_reads_still_run(
            self, how, terminal, tmp_path):
        """A second Ctrl-C had boxman leave at once, and the reads' threads
        end with boxman: a runner ended in the middle of its stop, and the
        command it was stopping, one that had not ended on its SIGINT, never
        had the SIGTERM or the SIGKILL. With a terminal, where no guardian
        ends what boxman leaves, it ran on (#311 review). The second Ctrl-C
        has those commands killed now, and boxman leaves once they have
        ended. The ones here ignore SIGINT and SIGTERM, and the SIGHUP that
        the kernel sends them as boxman, which leads its session in this
        test, ends."""
        import os
        import signal

        marks = tmp_path / "marks"
        marks.mkdir()
        up = tuple(marks / f"pid-{item}" for item in range(4))
        timings = {}
        try:
            out, err, code = _interrupt(tmp_path, """
import sys
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
marks = sys.argv[1]
def read(item):
    shell.run(f"sh -c 'trap \\"\\" INT TERM HUP; echo $$ > {marks}/pid-{item}; exec sleep 60'",
              hide=True, warn=True)
    return item
with shell.interrupt_on_signals():
    with InOrder(read, range(4), 4) as outcomes:
        print([outcome.result() for outcome in outcomes], flush=True)
""", [marks], [up, 0.3, up], how=[how, how], terminal=terminal, timings=timings)
            left = [path.name for path in up if _running(path)]
            assert code == -signal.SIGINT, (out, err)
            assert not left
            # at once: none of the stop's graces, ten seconds and two
            assert timings["ended"] - timings["first"] < 3
        finally:
            for path in up:
                if _running(path):
                    os.kill(int(path.read_text()), signal.SIGKILL)

    def test_a_process_a_reads_command_leaves_behind_in_its_group_is_stopped_too(
            self, tmp_path):
        """Without a terminal, a process that a read's command leaves behind
        as it ends on its SIGINT, in its group but no longer below it, is
        found by no walk down from the command, which has gone: the group is
        then sent the signal once more, and the stop does not wait out the
        SIGINT's grace for the SIGTERM to end that process (#309)."""
        import os
        import signal

        up, left = tmp_path / "up", tmp_path / "up-left"
        timings = {}
        try:
            out, err, code = _interrupt(
                tmp_path, _A_READ_RUNS_A_COMMAND, [_program(_LEAVES_A_PROCESS_BEHIND, up)],
                [up], timings=timings)
            assert code == -signal.SIGINT, (out, err)
            assert left.exists() and not _running(left)
            # by the SIGINT sent once more: the SIGTERM comes ten seconds on
            assert timings["ended"] - timings["first"] < 5
        finally:
            if _running(left):
                os.kill(int(left.read_text()), signal.SIGKILL)

    def test_with_a_terminal_a_process_signalled_as_it_appeared_is_waited_for_too(
            self, tmp_path):
        """With a terminal, where a command has no group of its own, a stop
        has ended once every process it signalled has: one that appeared
        during the stop, and was sent the signal then (#309), is one of
        them, and boxman does not leave it in the middle of handling that
        signal when the command itself has ended."""
        import signal

        up, below = tmp_path / "up", tmp_path / "up-below"
        out, err, code = _interrupt(
            tmp_path, _A_READ_RUNS_A_COMMAND, [_program(_HANDS_OVER_ON_SIGINT, up)],
            [up], how="alone", terminal=True)
        still_there = _running(below)
        assert code == -signal.SIGINT, (out, err)
        assert not still_there
        assert (tmp_path / "up-below.sigint").exists()

    def test_with_a_terminal_a_command_the_ctrl_c_missed_is_sent_its_own_sigint(
            self, monkeypatch, tmp_path):
        """A read's command that starts after the terminal's Ctrl-C, before
        the main thread's handler has begun the stop, has had no SIGINT: the
        read's runner sends it one. The look for a Ctrl-C that Python
        dropped is the main thread's alone: taken for that, the command
        would be left to the end of its grace."""
        import threading
        import time

        from boxman.utils import shell

        up, ended = tmp_path / "up", []
        monkeypatch.setattr(shell, "_has_terminal", lambda: True)

        def read():
            try:
                shell.run(f"echo > {up}; exec sleep 60", hide=True, warn=True)
            except KeyboardInterrupt:
                ended.append("stopped")

        thread = threading.Thread(target=read)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not up.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            began = time.monotonic()
            shell.stop_commands()
            thread.join(30)
            took = time.monotonic() - began
        finally:
            shell._end_stop()
        assert ended == ["stopped"]
        assert took < shell._StoppingLocal.STOP_TIMEOUT / 2

    def test_once_a_stop_has_begun_another_thread_starts_no_command_at_all(self, monkeypatch):
        """A thread other than the main one is refused a command once a stop
        has begun (#294 review), before anything is started: a command
        started and stopped at once ends the same way, but has run
        meanwhile. The main thread, which the KeyboardInterrupt reaches, ends
        the stop when it starts a command again."""
        import threading

        from boxman.utils import shell

        started, ends = [], []
        real = shell._StoppingLocal._start

        def start(self, *args, **kwargs):
            started.append(threading.current_thread() is threading.main_thread())
            return real(self, *args, **kwargs)

        def on_another_thread():
            def runs():
                try:
                    ends.append(shell.run("true", hide=True).exited)
                except KeyboardInterrupt:
                    ends.append("refused")
            thread = threading.Thread(target=runs)
            thread.start()
            thread.join(30)

        monkeypatch.setattr(shell._StoppingLocal, "_start", start)
        shell.stop_commands()
        try:
            on_another_thread()
            assert (ends, started) == (["refused"], [])
            assert shell.run("true", hide=True).ok
            on_another_thread()
            assert (ends, started) == (["refused", 0], [True, False])
        finally:
            shell._end_stop()

    def test_with_a_terminal_a_stop_ends_even_when_no_helper_can_be_started(self, tmp_path):
        """The signals of a stop came from a helper process alone, and a
        stop with none to be had, at a limit on processes, never ended
        (#294 review): the SIGKILL goes straight to the command now, and the
        others do too when the helper cannot be run."""
        import os
        import resource

        up, after = tmp_path / "up", tmp_path / "after"

        def no_more_processes(child):
            resource.prlimit(child.pid, resource.RLIMIT_NPROC, (1, 1))

        timings = {}
        out, err, code = _interrupt(
            tmp_path, _RUN_IN_A_CHILD,
            [f"trap '' INT TERM; {_program(_IGNORES_SIGINT_AND_SIGTERM, up)}; touch {after}"],
            [_once(up, no_more_processes), up], how=["terminal"], timings=timings,
            env=dict(os.environ, RUN="run", STOP_TIMEOUT="1", TERM_TIMEOUT="1"))
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert timings["ended"] - timings["first"] < 10
        assert not _running(up)
        assert not after.exists()


#: a stand-in for ssh: it sets the terminal as ssh does, without echo or
#: line editing, writes its PID to the file UP names, and puts the
#: terminal back when it is told to end, by SIGTERM or SIGHUP, saying so
#: with ``<UP>.ended``
_SSH = """\
import os, signal, sys, termios, time
before = termios.tcgetattr(0)
raw = termios.tcgetattr(0)
raw[3] &= ~(termios.ICANON | termios.ECHO)
termios.tcsetattr(0, termios.TCSANOW, raw)
def end(*_):
    termios.tcsetattr(0, termios.TCSANOW, before)
    open(os.environ["UP"] + ".ended", "w").close()
    sys.exit(0)
signal.signal(signal.SIGTERM, end)
signal.signal(signal.SIGHUP, end)
with open(os.environ["UP"] + ".tmp", "w") as up:
    up.write(str(os.getpid()))
os.replace(os.environ["UP"] + ".tmp", os.environ["UP"])
time.sleep(60)
end()
"""


@pytest.mark.usefixtures("no_leftovers")
class TestInteractiveSessions:
    """
    ``boxman ssh``, ``exec`` and ``run`` hand the terminal to the program.
    Under the handlers ``main()`` has, a SIGTERM to boxman raised a
    KeyboardInterrupt in ``subprocess.run``, which killed ssh a quarter of a
    second later: ssh could not put the terminal back, and left it without
    echo (#294 review).
    """

    def test_a_sigterm_to_boxman_leaves_ssh_to_put_the_terminal_back(self, tmp_path):
        import os
        import signal
        import subprocess
        import sys
        import termios
        import time
        from pathlib import Path

        bindir, workspace, up = tmp_path / "bin", tmp_path / "ws", tmp_path / "up"
        bindir.mkdir()
        workspace.mkdir()
        (bindir / "ssh").write_text(f"#!{sys.executable}\n" + _SSH)
        (bindir / "ssh").chmod(0o755)
        conf = tmp_path / "conf.yml"
        conf.write_text(
            "version: '1.0'\nproject: ssh_term\n"
            f"workspace:\n  path: {workspace}\n  gateway_host: localhost\n"
            f"clusters:\n  c1:\n    workdir: {workspace}\n    vms:\n      node01: {{}}\n")
        env = dict(os.environ, UP=str(up), HOME=str(tmp_path), TERM="xterm",
                   PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        master, slave = os.openpty()
        boxman = subprocess.Popen(
            [sys.executable, "-c", _SIGINT_AS_PYTHON_SETS_IT + _THE_PTY_AS_ITS_TERMINAL
             + "from boxman.scripts.app import main\nmain()",
             "--conf", str(conf), "ssh", "node01"],
            env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        try:
            deadline = time.monotonic() + 30
            while not up.exists():
                assert boxman.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            boxman.send_signal(signal.SIGTERM)
            boxman.wait(timeout=10)
            # boxman has gone, at once, as before; ssh, not killed, ends on
            # its own (the terminal's hangup, here, as boxman led its
            # session) and puts the terminal back
            assert boxman.returncode == -signal.SIGTERM
            if _running(up):
                os.kill(int(up.read_text()), signal.SIGTERM)
            assert _gone_within(up, 5)
            assert (tmp_path / "up.ended").exists()
            line_editing = termios.tcgetattr(master)[3]
            assert line_editing & termios.ICANON and line_editing & termios.ECHO
        finally:
            if boxman.poll() is None:
                os.killpg(boxman.pid, signal.SIGKILL)
                boxman.wait()
            if _running(up):
                os.kill(int(up.read_text()), signal.SIGKILL)
            os.close(master)


@pytest.mark.usefixtures("no_leftovers")
class TestTheGuardianAndTheStopState:

    def test_a_guardian_that_died_is_replaced(self, tmp_path):
        """A guardian killed, or crashed, was taken for there to the end,
        and nothing ended the commands of a boxman killed after it (#294
        review)."""
        import os
        import signal

        up, go, gone = tmp_path / "up", tmp_path / "go", tmp_path / "guardian-gone"

        def kill_the_guardian(child):
            for name in os.listdir("/proc"):
                try:
                    with open(f"/proc/{name}/stat") as stat:
                        parent = int(stat.read().rsplit(")", 1)[1].split()[1])
                    with open(f"/proc/{name}/cmdline", "rb") as cmdline:
                        guardian = parent == child.pid and b"groups = set()" in cmdline.read()
                except (OSError, ValueError, IndexError):
                    continue
                if guardian:
                    os.kill(int(name), signal.SIGKILL)
                    gone.touch()
            go.touch()

        out, err, code = _interrupt(tmp_path, f"""
import os, sys, time
from boxman.utils import shell
shell.run("true", hide=True)
open({str(tmp_path / 'ran')!r}, "w").close()
while not os.path.exists({str(go)!r}):
    time.sleep(0.05)
shell.run(sys.argv[1], hide=True, warn=True)
""", [f"{_program(_TRAPS_SIGINT, up)}; true"],
            [_once(tmp_path / "ran", kill_the_guardian), up],
            how=[("group", signal.SIGKILL)])
        assert gone.exists(), err
        assert code == -signal.SIGKILL, err
        assert _gone_within(up, 5)

    def test_a_guardian_that_could_not_start_is_tried_again_and_warned_of_once(
            self, monkeypatch):
        import os

        from boxman import log
        from boxman.utils import shell

        warned, starts = [], []
        real_start = shell._start_guardian

        def start():
            starts.append(True)
            return None if len(starts) == 1 else real_start()

        monkeypatch.setattr(shell, "_guardian", None)
        monkeypatch.setattr(shell, "_guarded", set())
        monkeypatch.setattr(shell, "_guardian_warned", False)
        monkeypatch.setattr(shell, "_start_guardian", start)
        monkeypatch.setattr(log, "warning", lambda message, *a, **k: warned.append(message))
        try:
            assert shell._live_guardian() is None
            assert shell._live_guardian() is None or len(starts) == 2
            pipe = shell._live_guardian()
            assert pipe is not None and shell._guardian[0] == os.getpid()
            assert len(warned) == 1
        finally:
            shell._drop_guardian()

    def test_a_stop_signal_from_before_a_run_sends_its_command_no_second_sigint(
            self, tmp_path):
        """A SIGTERM outside any run left its mark for the next stop: with a
        terminal, a Ctrl-C there then had the command sent a second SIGINT,
        as if a signal had asked for the stop (#294 review)."""
        import os

        up, sleeping = tmp_path / "up", tmp_path / "sleeping"
        out, err, code = _interrupt(tmp_path, f"""
import sys, time
from boxman.utils import shell
with shell.interrupt_on_signals():
    try:
        open({str(sleeping)!r}, "w").close()
        time.sleep(30)
    except KeyboardInterrupt:
        pass
    try:
        shell.run(sys.argv[1], hide=True, warn=True)
    except KeyboardInterrupt:
        print("STOPPED", flush=True)
""", [_program(_TRAPS_SIGINT, up)], [sleeping, up], how=["sigterm", "terminal"],
            env=dict(os.environ))
        assert (out.split(), code) == (["STOPPED"], 0), err
        assert (tmp_path / "up.sigints").read_text().splitlines() == ["SIGINT"]

    def test_a_signal_as_the_stop_begins_or_ends_is_raised_and_hangs_nothing(self, tmp_path):
        """The mark of a stop was a ``threading.Event``, whose ``set()`` and
        ``clear()`` hold a lock that is not re-entrant. A signal whose
        handler ran while the main thread was inside either -- in another
        signal's handler, on the way out of a scan (``stop_commands``), or
        as a command starts, which ends the stop before -- began the stop,
        set the mark, and waited for that lock for good, as did every signal
        after it: only a SIGKILL ended boxman (#311 review). Here a signal
        is raised as each line that runs within those begins, in turn."""
        calls = ["stop_commands", "_end_stop", "a_ctrl_c", "a_sigterm"]
        out, err, code = _interrupt(tmp_path, """
import os, signal, sys, threading, time
from boxman.utils import shell
where = []
def gives_up():
    time.sleep(20)
    print("HUNG", *where, flush=True)
    os._exit(3)
threading.Thread(target=gives_up, daemon=True).start()
def signalled_at_each_line(call, number):
    # *call*, once for each line that runs within it, with *number* raised
    # as that line begins: how many lines, and how many of them raised
    at = raised = 0
    while True:
        seen, fired = 0, False
        def line(frame, event, arg):
            nonlocal seen, fired
            if event == "line":
                seen += 1
                if seen > at and not fired:
                    fired = True
                    where[:] = [call.__name__, frame.f_code.co_name, frame.f_lineno]
                    signal.raise_signal(number)
            return line
        sys.settrace(lambda frame, event, arg: line)
        try:
            call()
        except KeyboardInterrupt:
            raised += fired
        finally:
            sys.settrace(None)
        if not fired:
            return at, raised
        at += 1
def a_ctrl_c():
    signal.raise_signal(signal.SIGINT)
def a_sigterm():
    signal.raise_signal(signal.SIGTERM)
with shell.interrupt_on_signals():
    for call in (shell.stop_commands, shell._end_stop, a_ctrl_c, a_sigterm):
        for number in (signal.SIGINT, signal.SIGTERM):
            print(call.__name__, *signalled_at_each_line(call, number), flush=True)
""", [], [])
        ends = [line.split() for line in out.splitlines()]
        assert [end[0] for end in ends] == [call for call in calls for _number in range(2)], (out, err)
        for _call, lines, raised in ends:
            assert int(lines) >= 2 and raised == lines, (out, err)

    def test_a_hurried_stop_kills_a_command_on_another_thread_and_waits_for_that(self, tmp_path):
        """``hurry_commands``, which a scan's way out calls on a second
        Ctrl-C: a command another thread is running is killed, with none of
        the stop's graces, and has ended when it returns (#311 review). The
        one here ignores SIGINT and SIGTERM."""
        import os
        import signal
        import threading
        import time

        from boxman.utils import shell

        up, ends = tmp_path / "up", []

        def runs():
            try:
                ends.append(shell.run(
                    f"sh -c 'trap \"\" INT TERM; echo $$ > {up}.tmp; mv {up}.tmp {up}; "
                    "exec sleep 60'", hide=True, warn=True).exited)
            except KeyboardInterrupt:
                ends.append("stopped")

        thread = threading.Thread(target=runs)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not up.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            began = time.monotonic()
            shell.hurry_commands(8)
            took, left = time.monotonic() - began, _running(up)
        finally:
            shell._end_stop()
            if _running(up):
                os.kill(int(up.read_text()), signal.SIGKILL)
            thread.join(30)
        assert not left
        # none of the graces, ten seconds and then two
        assert took < 5
        assert ends == ["stopped"]

    def test_a_command_started_again_ends_a_hurried_stop_as_any_other(self):
        from boxman.utils import shell

        shell.hurry_commands(0)
        try:
            assert shell._STOPPING.is_set() and shell._HURRY.is_set()
            assert shell.run("true", hide=True).ok
            assert not shell._STOPPING.is_set() and not shell._HURRY.is_set()
        finally:
            shell._HURRY.clear()
            shell._end_stop()

    def test_the_commands_under_way_on_other_threads_are_counted_however_they_end(self):
        """What ``hurry_commands`` waits for: a command left in the count
        would hold a second Ctrl-C up for the whole of its wait, and one not
        counted would be left running."""
        import threading
        import time

        import invoke

        from boxman.utils import shell

        ends = []

        def runs(command):
            def target():
                try:
                    ends.append(shell.run(command, hide=True).exited)
                except (invoke.exceptions.Failure, KeyboardInterrupt) as error:
                    ends.append(type(error).__name__)
            thread = threading.Thread(target=target)
            thread.start()
            return thread

        assert shell._under_way == 0
        try:
            under_way = runs("sleep 0.5")
            deadline = time.monotonic() + 30
            while not shell._under_way and time.monotonic() < deadline:
                time.sleep(0.01)
            assert shell._under_way == 1
            under_way.join(30)
            assert (ends, shell._under_way) == ([0], 0)
            # one that failed, and one refused, a stop having begun
            runs("false").join(30)
            assert (ends, shell._under_way) == ([0, "UnexpectedExit"], 0)
            shell.stop_commands()
            runs("true").join(30)
            assert (ends, shell._under_way) == ([0, "UnexpectedExit", "KeyboardInterrupt"], 0)
        finally:
            shell._end_stop()

    def test_a_forked_child_starts_with_no_command_under_way(self, tmp_path):
        """A worker process is forked with the main thread alone: none of
        the commands other threads were running is its own to wait for, and
        the lock their count is kept under, which one of them may have held
        at the fork, is a new one there."""
        out, err, code = _interrupt(tmp_path, """
import os, threading, time
from boxman.utils import shell
ran = threading.Thread(target=lambda: shell.run("sleep 1", hide=True))
ran.start()
while not shell._under_way:
    time.sleep(0.01)
with shell._under_way_lock:
    child = os.fork()
    if not child:
        free = shell._under_way_lock.acquire(timeout=5)
        os._exit(shell._under_way + (0 if free else 2))
status = os.waitpid(child, 0)[1]
print("FORKED", shell._under_way, os.waitstatus_to_exitcode(status), flush=True)
ran.join()
print("ENDED", shell._under_way, flush=True)
""", [], [])
        assert (out.split(), code) == (["FORKED", "1", "0", "ENDED", "0"], 0), err


#: a child that runs ``boxman ps`` through ``main()`` over and over, the
#: conf file its argument, with a virsh that sleeps; or, with no argument, a
#: ``sleep`` with a pty, as no verb runs one. Each run has a Ctrl-C at
#: the next line of the first look the runner takes at the command, as it
#: waits for it (``wait``), as it stops it (``stop``: one more, during the
#: stop a first began), or once it has ended (``ended``); the last run of
#: each has it just after that look. It says how each run ended, the signals
#: its command was sent, and whether boxman saw it end or gave up on it; the
#: first it gave up on is the last it runs
_A_CTRL_C_IN_EACH_LINE_OF_A_LOOK = """
import os, sys, time
from boxman.scripts.app import main
from boxman.utils import shell
Runner = shell._StoppingLocal
Runner.TERM_TIMEOUT = Runner.KILL_TIMEOUT = 1
real_look, real_start = Runner.process_is_finished.fget, Runner.start
runners = []
def start(self, command, *args):
    assert " list " in command or self.using_pty, command
    runners.append(self)
    return real_start(self, command, *args)
def sleeps(pid):
    # only a program that is up takes every SIGINT: bash, as it starts, can
    # lose one to a helper that a BASH_ENV file runs, and with a pty, the
    # child has boxman's own handler until it execs
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with open(f"/proc/{pid}/cmdline") as cmdline:
            if cmdline.read().startswith("sleep"):
                return
        time.sleep(0.001)
    sys.exit("the command is not up")
def interrupted_at(which, at):
    seen, where, looked = 0, None, False
    def line(frame, event, arg):
        nonlocal seen, where
        if event == "line":
            seen += 1
            if seen > at and where is None:
                where = f"{frame.f_code.co_name}:{frame.f_lineno}"
                signal.raise_signal(signal.SIGINT)
        return line
    def look(self):
        nonlocal looked
        if not looked and not self.interrupted:
            sleeps(self.group)
        if which == "stop" and not self.interrupted:
            signal.raise_signal(signal.SIGINT)
        if looked:
            return real_look(self)
        looked = True
        if which == "ended":
            os.killpg(self.group, signal.SIGKILL)
            os.waitid(os.P_PID, self.group, os.WEXITED | os.WNOWAIT)
        sys.settrace(lambda frame, event, arg: line)
        try:
            finished = real_look(self)
        finally:
            sys.settrace(None)
        if where is None:
            signal.raise_signal(signal.SIGINT)
        return finished
    Runner.process_is_finished = property(look)
    runners.clear()
    try:
        if len(sys.argv) > 1:
            main()
        else:
            # no fallback: invoke runs it without one where stdout is none
            shell.run("exec sleep 60", pty=True, fallback=False, hide=True)
        how = "RETURNED"
    except KeyboardInterrupt:
        how = "STOPPED"
    [runner] = runners
    assert runner.using_pty == (len(sys.argv) == 1)
    gave_up = getattr(runner, "abandoned", False)
    print(which, where, how, "GAVE-UP" if gave_up else "ENDED", *map(int, runner.sent), flush=True)
    if gave_up:
        sys.exit(1)
    return where
Runner.start = start
if len(sys.argv) > 1:
    sys.argv = ["boxman", "--conf", sys.argv[1], "ps", "-q"]
for which in ("wait", "stop", "ended"):
    at = 0
    while interrupted_at(which, at):
        at += 1
"""


#: a child that runs a command over and over: ``boxman ps`` through
#: ``main()``, the conf file its argument, with a virsh that sleeps; or, with
#: no argument, a ``sleep`` with a time limit, for which invoke starts a
#: thread too. Each run has a Ctrl-C at the next line of what starts the
#: command and its threads: the runner's own, and ``Thread.start()``'s, down
#: to the lock its Condition lets go of. A new thread runs only once the main
#: one waits for it, so each run goes through the same lines. It says how
#: each run ended, what became of its command, and whether the handlers of
#: the signals that stop boxman were put back; the first Ctrl-C to come after
#: all those lines is the last
_A_CTRL_C_IN_EACH_LINE_OF_A_START = """
import os, sys, threading, time
from boxman.scripts.app import main
from boxman.utils import shell
Runner = shell._StoppingLocal
Runner.STOP_TIMEOUT = Runner.TERM_TIMEOUT = Runner.KILL_TIMEOUT = 1
numbers = (signal.SIGINT, *shell.STOP_SIGNALS)
real_start, real_wait, real_run = Runner.start, Runner.wait, Runner.run
real_inner = threading.Thread._bootstrap_inner
ours = {real_start.__code__, threading.Thread.start.__code__,
        getattr(getattr(shell, "_signals_held_back", None), "__wrapped__", real_start).__code__}
def inner(self):
    while not (self._started._cond._waiters or over):
        time.sleep(0.0002)
    real_inner(self)
def interrupted_at(at):
    global over
    seen, where, sent, runners, back = 0, None, False, [], []
    def ctrl_c():
        nonlocal sent
        if not sent:
            sent = True
            signal.raise_signal(signal.SIGINT)
    def line(frame, event, arg):
        nonlocal seen, where
        if event == "line":
            seen += 1
            if seen > at and where is None:
                where = f"{frame.f_code.co_name}:{frame.f_lineno}"
                ctrl_c()
        return line
    def call(frame, event, arg):
        if frame.f_code in ours or (frame.f_code.co_filename == threading.__file__
                                    and frame.f_back.f_trace is line):
            return line
    def start(self, *args):
        runners.append(self)
        sys.settrace(call)
        return real_start(self, *args)
    def wait(self):
        sys.settrace(None)
        ctrl_c()
        return real_wait(self)
    def run(self, *args, **kwargs):
        handlers = [signal.getsignal(number) for number in numbers]
        try:
            return real_run(self, *args, **kwargs)
        finally:
            sys.settrace(None)
            back.append(handlers == [signal.getsignal(number) for number in numbers])
    Runner.start, Runner.wait, Runner.run = start, wait, run
    over = False
    try:
        if len(sys.argv) > 1:
            main()
        else:
            with shell.interrupt_on_signals():
                shell.run("exec sleep 60", timeout=50, hide=True)
        how = "RETURNED"
    except (KeyboardInterrupt, RuntimeError) as error:
        how = type(error).__name__
    over = True
    [runner] = runners
    process = getattr(runner, "process", None)
    end = "NONE"
    if process is not None:
        try:
            os.kill(process.pid, 0)
            end = "RUNS-ON"
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            end = "ENDED"
    if runner._timer:
        runner._timer.cancel()
    print(where, how, end, "BACK" if back == [True] else "NOT-BACK", flush=True)
    return where
threading.Thread._bootstrap_inner = inner
if len(sys.argv) > 1:
    sys.argv = ["boxman", "--conf", sys.argv[1], "ps", "-q"]
at = 0
while interrupted_at(at):
    at += 1
"""

#: a child in which Python drops a Ctrl-C, raised as it frees an object:
#: at the runner's step its first argument names, as it runs the command its
#: second names, or ``boxman ps`` with the conf file of that name; with a
#: third, inside the hold a scan's wait uses, which counts it
_A_CTRL_C_THAT_PYTHON_DROPS = """
import contextlib, sys
from boxman.scripts.app import main
from boxman.utils import shell
step, command, *held = sys.argv[1:]
class Freed:
    def __del__(self):
        signal.raise_signal(signal.SIGINT)
real = getattr(shell._StoppingLocal, step)
def interrupted(self, *args, **kwargs):
    Freed()
    return real(self, *args, **kwargs)
setattr(shell._StoppingLocal, step, interrupted)
hold = shell.CtrlCsHeldBack()
try:
    if command.endswith(".yml"):
        sys.argv = ["boxman", "--conf", command, "ps", "-q"]
        main()
    else:
        with shell.interrupt_on_signals(), hold if held else contextlib.nullcontext():
            shell.run(command, hide=True)
    print("RETURNED", hold.taken)
except KeyboardInterrupt:
    print("STOPPED")
"""

#: a child in which SIGINT is ignored, and a SIGTERM comes as a thread that
#: reads its command's output starts: once the Condition ``Thread.start()``
#: waits on has let go of its lock. It says how the run ended, and whether
#: the command had by then
_A_SIGTERM_AS_A_THREAD_STARTS_WITH_SIGINT_IGNORED = """
import os, threading
from boxman.utils import shell
signal.signal(signal.SIGINT, signal.SIG_IGN)
Runner, runners = shell._StoppingLocal, []
Runner.STOP_TIMEOUT = 0.1
real_start, real_release = Runner.start, threading.Condition._release_save
def release(self):
    threading.Condition._release_save = real_release
    saved = real_release(self)
    signal.raise_signal(signal.SIGTERM)
    return saved
def start(self, *args):
    real_start(self, *args)
    runners.append(self)
    threading.Condition._release_save = release
Runner.start = start
try:
    with shell.interrupt_on_signals():
        shell.run("exec sleep 60", hide=True)
    how = "RETURNED"
except (KeyboardInterrupt, RuntimeError) as error:
    how = type(error).__name__
pid = runners[0].process.pid
try:
    os.kill(pid, 0)
    print(how, "RUNS-ON")
    os.killpg(pid, signal.SIGKILL)
except ProcessLookupError:
    print(how, "ENDED")
"""


@pytest.fixture
def ps_conf(tmp_path):
    """The conf of a project whose virsh sleeps for as long as the file
    ``sleeps`` says, for ``boxman ps``. One that slept to its end makes the
    file ``slept``."""
    (tmp_path / "sleeps").write_text("60")
    virsh = tmp_path / "virsh"
    virsh.write_text(
        f"#!/bin/sh\nread s < {tmp_path / 'sleeps'}\nsleep $s && : > {tmp_path / 'slept'}\n")
    virsh.chmod(0o755)
    conf = tmp_path / "conf.yml"
    conf.write_text(
        "version: '1.0'\nproject: looks\n"
        "provider:\n  libvirt:\n    uri: qemu:///system\n    use_sudo: false\n"
        f"    virsh_cmd: {virsh}\n"
        f"clusters:\n  c1:\n    workdir: {tmp_path / 'ws'}\n    vms:\n      node01: {{}}\n")
    return conf


@pytest.fixture
def no_bash_env(monkeypatch):
    """A bash that reads a BASH_ENV file as it starts can lose a SIGINT to a
    helper that file runs, and these come as the command starts."""
    monkeypatch.delenv("BASH_ENV", raising=False)


@pytest.mark.usefixtures("no_bash_env")
class TestACtrlCAsACommandStarts:
    """
    ``Thread.start()`` waits for the new thread on a Condition. A
    KeyboardInterrupt raised there once the Condition had let go of its lock
    became ``RuntimeError: release unlocked lock``, which the runner did not
    take for one: boxman ended with a traceback, and the command ran on
    without it. One raised as Python freed an object was dropped, and boxman
    went on as if there had been none.
    """

    @pytest.mark.parametrize("limit", [False, True], ids=["boxman-ps", "with-a-time-limit"])
    def test_a_ctrl_c_at_any_line_of_a_start_stops_the_command(self, limit, ps_conf, tmp_path):
        """And puts each handler back: one raised as SIGINT's was back, and
        the others' were not, left boxman deaf to a SIGTERM."""
        out, err, code = _interrupt(
            tmp_path, _A_CTRL_C_IN_EACH_LINE_OF_A_START, [] if limit else [ps_conf], [])
        assert code == 0, (out, err)
        runs = [line.split() for line in out.splitlines()]
        wrong = [run for run in runs
                 if run[1] != "KeyboardInterrupt" or run[2] == "RUNS-ON" or run[3] != "BACK"]
        assert not wrong, "\n".join(map(" ".join, wrong))
        # Thread.start(), its Event's and its Condition's wait, and the lock
        # let go of there, for each of the threads
        within = [run[0].split(":")[0] for run in runs]
        threads = 3 if limit else 2
        assert within.count("_release_save") == threads, out
        assert within.count("wait") > 5 * threads and within.count("start") > 5 * threads, out

    def test_a_sigterm_there_stops_it_too_with_sigint_ignored(self, tmp_path):
        """boxman started in the background of a script has SIGINT ignored,
        and a SIGTERM is what stops it. That one raises the
        KeyboardInterrupt itself, where it goes through SIGINT's handler
        otherwise, so holding SIGINT back alone is not enough."""
        out, err, code = _interrupt(
            tmp_path, _A_SIGTERM_AS_A_THREAD_STARTS_WITH_SIGINT_IGNORED, [], [])
        assert (out.split(), code) == (["KeyboardInterrupt", "ENDED"], 0), err

    def test_a_command_that_cannot_start_leaves_the_handlers_as_they_were(self):
        """The hold is given up on the way out of a failure too: boxman
        would take no Ctrl-C, and no SIGTERM, from then on."""
        import signal

        from boxman.utils import shell

        signals = (signal.SIGINT, *shell.STOP_SIGNALS)
        found = [signal.getsignal(number) for number in signals]
        try:
            with shell.interrupt_on_signals():
                before = [signal.getsignal(number) for number in signals]
                with pytest.raises(FileNotFoundError):
                    shell.run("true", hide=True, shell="/no/such/shell")
                after = [signal.getsignal(number) for number in signals]
        finally:
            for number, handler in zip(signals, found, strict=True):
                signal.signal(number, handler)
        assert after == before

    @pytest.mark.parametrize(("step", "command", "held", "end"), [
        # as the runner is about to wait for it
        ("_finish", None, [], "STOPPED"),
        # once it has ended, before boxman's next step
        ("generate_result", "true", [], "STOPPED"),
        ("generate_result", "exit 3", [], "STOPPED"),
        # one a scan's wait counted is that wait's to raise
        ("_finish", "true", ["held"], "RETURNED 1"),
    ], ids=["boxman-ps", "ended", "failed", "counted"])
    def test_one_that_python_drops_still_stops_boxman(
            self, step, command, held, end, ps_conf, tmp_path):
        (tmp_path / "sleeps").write_text("3")
        out, err, code = _interrupt(
            tmp_path, _A_CTRL_C_THAT_PYTHON_DROPS, [step, command or ps_conf, *held], [])
        assert (out.splitlines(), code) == ([end], 0), err
        assert ("KeyboardInterrupt" in err) is (not held)
        assert not (tmp_path / "slept").exists(), "the command was waited for, not stopped"


class TestACtrlCInALookAtTheCommand:
    """
    The runner looks at its command a hundred times a second, and
    ``Popen.poll()`` takes a lock to look. A KeyboardInterrupt raised once
    it had the lock, and before the ``try`` that lets go of it, left it
    held, and to every look after that the command was still running: the
    stop of one that had ended at its SIGINT waited out the SIGINT's grace,
    the SIGTERM's and the SIGKILL's, 17 seconds, and gave up on it.
    """

    @pytest.mark.parametrize("pty", [False, True], ids=["boxman-ps", "with-a-pty"])
    def test_a_ctrl_c_at_any_line_of_a_look_leaves_the_commands_end_to_be_seen(
            self, pty, tmp_path):
        """With a pty, where invoke asks ``waitpid`` itself, the look after
        one cut short as it reaped the command raised ChildProcessError."""
        import signal

        virsh = tmp_path / "virsh"
        virsh.write_text("#!/bin/sh\nexec sleep 60\n")
        virsh.chmod(0o755)
        conf = tmp_path / "conf.yml"
        conf.write_text(
            "version: '1.0'\nproject: looks\n"
            "provider:\n  libvirt:\n    uri: qemu:///system\n    use_sudo: false\n"
            f"    virsh_cmd: {virsh}\n"
            f"clusters:\n  c1:\n    workdir: {tmp_path / 'ws'}\n    vms:\n      node01: {{}}\n")
        out, err, code = _interrupt(
            tmp_path, _A_CTRL_C_IN_EACH_LINE_OF_A_LOOK, [] if pty else [conf], [])
        runs = [line.split() for line in out.splitlines()]
        assert "GAVE-UP" not in out, out
        assert code == 0, (out, err)
        # the first Ctrl-C has the command sent a SIGINT, one more moves on
        # to the SIGTERM, and one that has ended is sent nothing
        sent = {"wait": [str(int(signal.SIGINT))], "stop": [str(int(signal.SIGTERM))],
                "ended": []}
        for which, _where, *end in runs:
            assert end == ["STOPPED", "ENDED", *sent[which]], out
        # every kind of look had a Ctrl-C at several of its lines
        for which in sent:
            assert len([run for run in runs if run[0] == which]) > 3, out

    @pytest.mark.parametrize("pty", ["", "pty"], ids=["without-a-pty", "with-a-pty"])
    def test_how_the_command_ended_is_still_told(self, pty, tmp_path):
        """And told again: a look at a command already reaped asks the
        kernel no more, as its PID may be another command's by then."""
        # in a child: with a pty, invoke forks the process it runs in, and
        # sets up the pty on that one's own stdout, not on what pytest has there
        out, err, code = _interrupt(tmp_path, """
import sys
from boxman.utils import shell
runners, real_start = [], shell._StoppingLocal.start
def start(self, *args):
    runners.append(self)
    return real_start(self, *args)
shell._StoppingLocal.start = start
for command in ("true", "exit 3", "kill -TERM $$"):
    result = shell.run(command, hide=True, warn=True, pty=bool(sys.argv[1]), fallback=False)
    print(result.exited, runners[-1].process_is_finished, runners[-1].returncode())
""", [pty], [])
        assert (out.splitlines(), code) == (["0 True 0", "3 True 3", "-15 True -15"], 0), err


class TestWhatAStopInterrupts:

    def test_a_ledger_record_is_never_left_half_written(self, tmp_path):
        """#305's ledger of overlays to remove writes each record to a
        staging file, syncs it and renames it into place: a stop, which
        raises the KeyboardInterrupt wherever the code is, never leaves a
        record half written. A SIGTERM, at a moment of its own each time,
        while records are written one after another."""
        import random
        import signal

        from boxman.providers.libvirt.pending_overlays import PendingOverlays

        ledger, layers = tmp_path / "ledger", tmp_path / "layers"
        layers.mkdir()
        for each in range(50):
            (layers / f"nixos.{each}").write_text("overlay")
        writing = tmp_path / "writing"
        for round_ in range(8):
            out, err, code = _interrupt(tmp_path, f"""
import itertools
from boxman.providers.libvirt.pending_overlays import PendingOverlays
from boxman.utils import shell
ledger = PendingOverlays(directory={str(ledger)!r}, scope="local qemu:///system")
open({str(writing)!r}, "w").close()
with shell.interrupt_on_signals():
    for each in itertools.cycle(range(50)):
        ledger.record("vm{round_}", [([{str(layers)!r} + f"/nixos.{{each}}"], "/isos/nixos.iso")])
""", [], [_once(writing, lambda child: None), random.uniform(0.05, 0.4), writing],
                how=["sigterm"])
            assert code == -signal.SIGINT, err
            writing.unlink()
        records = PendingOverlays(directory=str(ledger), scope="local qemu:///system")
        assert records.chains()
        assert records.unreadable == {}


class TestWhatAStopReadsAndWaitsFor:

    def test_a_process_whose_name_is_not_utf8_is_read_and_skipped_without_a_crash(
            self, tmp_path, monkeypatch):
        """The kernel cuts a program's name at 15 bytes, inside a character
        as well: reading every process on the host, a stop raised
        UnicodeDecodeError on one, sent no signal, and the command outlived
        boxman (#311 review)."""
        import os
        import shutil
        import subprocess

        from boxman.utils import shell

        odd = tmp_path / ("\u00e9" * 9)
        shutil.copy("/bin/sleep", odd)
        named = subprocess.Popen([str(odd), "30"])
        try:
            with open(f"/proc/{named.pid}/comm", "rb") as comm:
                assert comm.read().rstrip(b"\n") == ("\u00e9" * 9).encode()[:15]
            assert shell._stat(named.pid)[0] in "RSD"
            # the walk through children lists, and the scan of every process
            assert os.getpid() in shell._tree(os.getpid())
            monkeypatch.setattr(shell, "_children_listed", lambda: False)
            assert os.getpid() in shell._tree(os.getpid())
            assert named.pid in shell._tree(os.getpid())
        finally:
            named.kill()
            named.wait()

    def test_a_pid_listed_below_a_command_and_since_another_processs_is_not_taken(
            self, monkeypatch):
        """A PID read from a list of children may have ended since, and be
        another process's by the time it is looked at: that one has another
        parent, and a stop must not signal it."""
        import subprocess

        from boxman.utils import shell

        if not shell._children_listed():
            pytest.skip("this kernel lists no thread's children")
        command, another = (subprocess.Popen(["/bin/sleep", "30"]) for _ in range(2))
        try:
            monkeypatch.setattr(
                shell, "_children", lambda pid: [another.pid] if pid == command.pid else [])
            assert set(shell._tree(command.pid)) == {command.pid}
        finally:
            for each in (command, another):
                each.kill()
                each.wait()

    def test_a_child_that_a_thread_other_than_the_first_started_is_found(self):
        """The kernel lists a child under the thread that started it: the
        children of a command with threads are not all in its first
        thread's list."""
        import os
        import subprocess
        import threading
        import time

        from boxman.utils import shell

        if not shell._children_listed():
            pytest.skip("this kernel lists no thread's children")
        started, done = [], threading.Event()

        def starts():
            started.append(subprocess.Popen(["/bin/sleep", "30"]))
            # the child is this thread's for as long as the thread is there
            done.wait(30)

        thread = threading.Thread(target=starts)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert started[0].pid in shell._children(os.getpid())
            assert started[0].pid in shell._tree(os.getpid())
        finally:
            done.set()
            thread.join()
            for child in started:
                child.kill()
                child.wait()

    def test_a_ctrl_c_as_the_items_are_handed_out_still_cancels_and_waits(self, tmp_path):
        """A Ctrl-C as InOrder made its outcomes, once every item was
        queued, left ``__enter__`` before the block was entered, so that no
        way out ran: nothing was cancelled or waited for, and the reads ran
        on after the scan (#311 review). It is taken where the outcomes are
        made now, and the way out runs from there."""
        out, err, code = _interrupt(tmp_path, """
import signal, threading, time
from boxman.providers.libvirt import scan_pool
from boxman.utils import shell
started, ended, lock = [], [], threading.Lock()
def read(item):
    with lock:
        started.append(item)
    time.sleep(0.05)
    with lock:
        ended.append(item)
    return item
made, entered = [], []
real = scan_pool._Outcome.__init__
def outcome(self, *args):
    if not made:
        # a Ctrl-C, its handler run here, as the first outcome is made
        signal.raise_signal(signal.SIGINT)
    made.append(True)
    real(self, *args)
scan_pool._Outcome.__init__ = outcome
try:
    with shell.interrupt_on_signals():
        with scan_pool.InOrder(read, range(200), 4) as outcomes:
            entered.append(True)
except KeyboardInterrupt:
    now = (len(started), len(ended))
    time.sleep(0.3)
    print("STOPPED", len(entered), *now, len(started), flush=True)
""", [], [])
        stopped = out.split()
        assert stopped[:2] == ["STOPPED", "0"], (out, err)
        # the reads under way were waited for, and none began after
        assert stopped[2] == stopped[3] == stopped[4] and int(stopped[2]) < 200, (out, err)

    def test_a_ctrl_c_in_the_cancel_on_the_way_out_still_cancels_the_items_left(self, tmp_path):
        """InOrder's way out cancelled the items not yet started outside the
        guard that waits for the rest: a further Ctrl-C there left items in
        the queue, and the pool read on past the scan (#311 review). A
        Ctrl-C is not raised inside the pool's workings now: the cancel goes
        on, and that second Ctrl-C ends the scan once it is done."""
        out, err, code = _interrupt(tmp_path, """
import signal, threading, time
from boxman.providers.libvirt import scan_pool
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
started, lock = [], threading.Lock()
def read(item):
    with lock:
        started.append(item)
    time.sleep(0.05)
    return item
real, cut = scan_pool._Reads.cancel, []
def cancel(pool):
    if not cut:
        # a further Ctrl-C, its handler run here, inside the cancel
        cut.append(True)
        signal.raise_signal(signal.SIGINT)
    return real(pool)
scan_pool._Reads.cancel = cancel
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(200), 4) as outcomes:
            outcomes[0].result()
            raise KeyboardInterrupt
except KeyboardInterrupt:
    ended = len(started)
    time.sleep(0.3)
    print("STOPPED", len(cut), ended, len(started), flush=True)
""", [], [])
        stopped = out.split()
        assert stopped[:2] == ["STOPPED", "1"], (out, err)
        # no read began after the scan, and few before its end
        assert stopped[2] == stopped[3] and int(stopped[2]) < 200, (out, err)

    def test_the_first_ctrl_c_waits_on_the_way_out_for_the_reads_under_way(self, tmp_path):
        """A Ctrl-C reaches the main thread as it waits for an outcome: the
        way out cancels the items not yet started, and waits for the reads
        under way, which end with the scan."""
        out, err, code = _interrupt(tmp_path, """
import signal, threading, time
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
main = threading.get_ident()
started, ended, lock = [], [], threading.Lock()
def read(item):
    with lock:
        started.append(item)
    time.sleep(1.0)
    with lock:
        ended.append(item)
    return item
def ctrl_c():
    time.sleep(0.2)
    signal.pthread_kill(main, signal.SIGINT)
threading.Thread(target=ctrl_c, daemon=True).start()
began = time.monotonic()
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(2000), 8) as outcomes:
            [outcome.result() for outcome in outcomes]
except KeyboardInterrupt:
    print("STOPPED", round(time.monotonic() - began, 2), len(started), len(ended), flush=True)
""", [], [])
        stopped = out.split()
        assert stopped[:1] == ["STOPPED"], (out, err)
        assert 1.0 <= float(stopped[1]) < 3, (out, err)
        assert stopped[2] == stopped[3] and int(stopped[2]) <= 16, (out, err)

    @pytest.mark.parametrize("second", ["SIGINT", "SIGTERM"])
    def test_a_second_ctrl_c_on_the_way_out_ends_the_scan_at_once(self, tmp_path, second):
        """Every Ctrl-C on the way out was held until the reads under way
        had ended, a SIGTERM too: a read stuck in Python kept boxman from
        ending until it was killed (#311 review). The first waits for the
        reads; a second, or a SIGTERM, ends the wait, and the scan, at
        once, the reads still running left to the stop, as before #311.
        The read left is on a daemon thread, so boxman then ends: Python
        waits for every thread of a ThreadPoolExecutor as it exits."""
        out, err, code = _interrupt(tmp_path, f"""
import os, signal, threading, time
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
began = time.monotonic()
sent = []
def read(item):
    if item == 0:
        threading.Event().wait()
    return item
def signals():
    for at, number in ((0.3, signal.SIGINT), (1.0, signal.{second})):
        time.sleep(max(0.0, at - (time.monotonic() - began)))
        sent.append(time.monotonic())
        os.kill(os.getpid(), number)
    # a boxman still there by now is waiting for the stuck read's thread
    time.sleep(5)
    os._exit(3)
threading.Thread(target=signals, daemon=True).start()
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(4), 4) as outcomes:
            [outcome.result() for outcome in outcomes]
except KeyboardInterrupt:
    now = time.monotonic()
    print("STOPPED", len(sent), round(now - sent[-1], 2), flush=True)
""", [], [])
        stopped = out.split()
        # not on the first: after the second, at once
        assert stopped[:2] == ["STOPPED", "2"], (out, err)
        assert float(stopped[2]) < 1.0, (out, err)
        # and boxman ends, the stuck read's thread not waited for
        assert code == 0, (out, err)

    def test_a_ctrl_c_as_the_way_out_begins_to_hold_is_raised_not_lost(self, tmp_path):
        """The way out read how many Ctrl-Cs had been taken once it held
        them back: one that landed as that hold began was in the count
        already, so nothing raised it, and a scan left normally went on as
        if nothing was pressed, with the stop begun (#311 review). The count
        is read before the hold begins now."""
        out, err, code = _interrupt(tmp_path, """
import signal, time
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
real, armed, landed = shell.CtrlCsHeldBack.__enter__, [], []
def enter(self):
    held = real(self)
    if armed and not landed:
        # a Ctrl-C, its handler run here, as the way out begins to hold
        landed.append(True)
        signal.raise_signal(signal.SIGINT)
    return held
shell.CtrlCsHeldBack.__enter__ = enter
def read(item):
    time.sleep(0.05)
    return item
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(4), 4) as outcomes:
            got = [outcome.result() for outcome in outcomes]
            armed.append(True)
        print("WENT ON", got, flush=True)
except KeyboardInterrupt:
    print("STOPPED", len(landed), flush=True)
""", [], [])
        assert out.split() == ["STOPPED", "1"], (out, err)

    @pytest.mark.parametrize("left", ["early", "on-an-error"])
    def test_a_ctrl_c_while_the_way_out_waits_is_raised_once_the_reads_have_ended(
            self, tmp_path, left):
        """The block left early, or on an error, and a Ctrl-C as the way out
        waits for the reads under way: the stop begins, the reads are waited
        for as on any first Ctrl-C, and the way out raises the
        KeyboardInterrupt -- in place of the error, if there was one. The
        wait holds it back, so nothing else does."""
        out, err, code = _interrupt(tmp_path, """
import signal, sys, threading, time
from boxman.providers.libvirt import scan_pool
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
started, ended, lock = [], [], threading.Lock()
def read(item):
    with lock:
        started.append(item)
    time.sleep(0.3)
    with lock:
        ended.append(item)
    return item
real, leaving, landed = scan_pool._wait_for_all, [], []
def wait(futures, held, enough):
    if leaving and not landed:
        # a Ctrl-C, its handler run here, as the way out waits
        landed.append(True)
        signal.raise_signal(signal.SIGINT)
    return real(futures, held, enough)
scan_pool._wait_for_all = wait
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(200), 4) as outcomes:
            while len(started) < 4:
                time.sleep(0.01)
            leaving.append(True)
            if sys.argv[1] == "on-an-error":
                raise ValueError("what the caller made of an outcome")
        print("WENT ON", flush=True)
except KeyboardInterrupt:
    print("STOPPED", len(landed), len(started), len(ended), shell._STOPPING.is_set(), flush=True)
except ValueError:
    print("AN ERROR", flush=True)
""", [left], [])
        stopped = out.split()
        assert stopped[:2] == ["STOPPED", "1"], (out, err)
        # the reads under way were waited for, and the stop had begun
        assert stopped[2] == stopped[3] and 4 <= int(stopped[2]) < 200, (out, err)
        assert stopped[4] == "True", (out, err)

    def test_a_ctrl_c_in_the_blocks_own_code_then_one_more_ends_the_scan_at_once(self, tmp_path):
        """A Ctrl-C handled in the block's own code, between two outcomes,
        where nothing holds it back, is raised there, and no wait of the
        pool's has counted it: on the way out, one more is the second, and
        ends the wait for a read that never does."""
        out, err, code = _interrupt(tmp_path, """
import os, signal, threading, time
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
inside, sent = threading.Event(), []
def read(item):
    if item == 0:
        threading.Event().wait()
    return item
def signals():
    inside.wait()
    for wait in (0.1, 0.4):
        time.sleep(wait)
        sent.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGINT)
    # a boxman still there by now waits for a third
    time.sleep(5)
    print("STILL WAITING", len(sent), flush=True)
    os._exit(3)
threading.Thread(target=signals, daemon=True).start()
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(4), 4) as outcomes:
            inside.set()
            while True:
                time.sleep(0.01)
except KeyboardInterrupt:
    print("STOPPED", len(sent), round(time.monotonic() - sent[-1], 2), flush=True)
""", [], [])
        stopped = out.split()
        assert stopped[:2] == ["STOPPED", "2"], (out, err)
        assert float(stopped[2]) < 1.0, (out, err)
        assert code == 0, (out, err)

    def test_with_sigint_ignored_a_sigterm_in_the_wait_for_a_read_is_raised_by_the_wait(
            self, tmp_path):
        """With SIGINT ignored, as in the background job of a script, a
        SIGTERM raises the KeyboardInterrupt itself, there being no handler
        of SIGINT's to: in a wait of the pool's it is held back as a Ctrl-C
        is, and the wait raises it, once it holds nothing."""
        waiting = tmp_path / "waiting"
        out, err, code = _interrupt(tmp_path, """
import signal, sys, time, traceback
from boxman.providers.libvirt import scan_pool
from boxman.providers.libvirt.scan_pool import InOrder
from boxman.utils import shell
signal.signal(signal.SIGINT, signal.SIG_IGN)
real = scan_pool.wait_for
def wait_for(*args, **kwargs):
    # the main thread is in the wait for an outcome from here on
    open(sys.argv[1], "w").close()
    return real(*args, **kwargs)
scan_pool.wait_for = wait_for
def read(item):
    time.sleep(1.0)
    return item
try:
    with shell.interrupt_on_signals():
        with InOrder(read, range(4), 4) as outcomes:
            [outcome.result() for outcome in outcomes]
except KeyboardInterrupt as stop:
    print("STOPPED", traceback.extract_tb(stop.__traceback__)[-1].name, flush=True)
""", [waiting], [waiting], how="sigterm")
        assert (out.split(), code) == (["STOPPED", "result"], 0), err

    def test_a_ctrl_c_in_the_wait_for_a_read_leaves_no_lock_of_its_held(self, tmp_path):
        """A KeyboardInterrupt raised in ``concurrent.futures.wait``, or in
        ``Future.result`` with a timeout, can leave the main thread holding
        the future's lock, or raise RuntimeError: the read that ends that
        future then waited for the lock for good, and the scan for the read,
        with eight reads under way and none to end (#311 review). A Ctrl-C
        in the wait begins the stop there and then, and is raised once the
        wait holds nothing."""
        out, err, code = _interrupt(tmp_path, """
import random, signal, threading, time
from concurrent.futures import Future
from boxman.providers.libvirt import scan_pool
from boxman.utils import shell
# no sleep in the wait: every Ctrl-C lands in what it does to look
scan_pool.POLL_S = 0
main = threading.get_ident()
future, done, held = Future(), threading.Event(), shell.CtrlCsHeldBack()
def ctrl_cs():
    # once the main thread is in the loop below
    time.sleep(0.2)
    while not done.is_set():
        signal.pthread_kill(main, signal.SIGINT)
        time.sleep(random.uniform(0.0002, 0.003))
taken = held_locks = 0
other = []
end = time.monotonic() + 2.2
def looks():
    global taken
    while time.monotonic() < end:
        try:
            scan_pool._Outcome(future, held).result()
        except KeyboardInterrupt:
            taken += 1
        except Exception as error:
            other.append(type(error).__name__)
        held_now()
def held_now():
    global held_locks
    if future._condition._is_owned():
        held_locks += 1
        while future._condition._is_owned():
            future._condition.release()
with shell.interrupt_on_signals():
    threading.Thread(target=ctrl_cs, daemon=True).start()
    while time.monotonic() < end:
        try:
            looks()
        except KeyboardInterrupt:
            # one raised outside the wait, by the handler as ever
            held_now()
    done.set()
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
print("TAKEN", taken, "HELD", held_locks, "OTHER", len(other), flush=True)
""", [], [])
        counts = out.split()
        assert counts[:1] == ["TAKEN"], (out, err)
        assert int(counts[1]) > 100, (out, err)
        assert (counts[3], counts[5]) == ("0", "0"), (out, err)

    def test_a_hold_on_a_reads_thread_counts_none_of_the_main_threads_ctrl_cs(self):
        """A read that reads with a pool of its own -- a domain's backing
        chains, in ``_files_used_by`` -- holds on its own thread, where no
        signal is handled, while the main thread holds in its wait for an
        outcome. The Ctrl-C is the main thread's to raise: counted by the
        read's hold, the last to begin, it would not end the main thread's
        wait, and a scan that then left with what it had would go on as if
        nothing had been pressed."""
        import threading

        from boxman.utils import shell

        mine, a_reads = shell.CtrlCsHeldBack(), shell.CtrlCsHeldBack()
        holding, leave = threading.Event(), threading.Event()

        def read():
            with a_reads:
                holding.set()
                leave.wait(30)

        thread = threading.Thread(target=read)
        with mine:
            thread.start()
            try:
                assert holding.wait(30)
                # what a handler asks, once it has begun the stop
                assert shell._held_back()
            finally:
                leave.set()
                thread.join()
        assert (mine.taken, a_reads.taken) == (1, 0)
        assert not shell._HOLDING

    def test_a_read_waits_for_the_stop_longer_than_a_slice_of_the_scans_wait(self):
        """A Ctrl-C the kernel hands a read's thread begins the stop only
        when the main thread's slice of its wait ends (``scan_pool.POLL_S``),
        and a read whose command died of that SIGINT waits SIGINT_STOP_WAIT
        for the stop, then takes the death for a failure and goes on (#309).
        The two are set in two modules: the wait has to outlast the slice,
        with room for the handler to run."""
        from boxman.providers.libvirt import scan_pool
        from boxman.utils import shell

        assert 2 * scan_pool.POLL_S <= shell._StoppingLocal.SIGINT_STOP_WAIT


class TestNoHandlerSwallowsACtrlC:
    """
    A KeyboardInterrupt is not an Exception, so ``except Exception`` lets
    it through; a bare ``except:``, or one that names BaseException or
    KeyboardInterrupt, stops it short of the top, and so does a
    ``contextlib.suppress`` of either, and boxman goes on to its next step
    (#294). Each such handler in src raises, or exits, whatever happened,
    but for the few that end a stop themselves.
    """

    #: (module, function) of the handlers that end a stop on purpose
    ENDS_A_STOP = {
        # the workers' cleanup, with SIGINT ignored
        ("boxman/manager.py", "_stop_parallel"),
        # another Ctrl-C hurries the stop on, to its end
        ("boxman/utils/shell.py", "_stop"),
        # a scan's read hands what it raised, a KeyboardInterrupt included,
        # to its outcome, which raises it on the main thread
        ("boxman/providers/libvirt/scan_pool.py", "_work"),
    }

    BROAD = ("BaseException", "KeyboardInterrupt")

    @staticmethod
    def _names(node):
        import ast
        return [getattr(each, "id", getattr(each, "attr", None))
                for each in (node.elts if isinstance(node, ast.Tuple) else [node])]

    def _ends_the_run(self, handler):
        """A ``raise``, or a ``sys.exit(...)``, among the handler's own
        statements: not one only some paths through it reach."""
        import ast
        for statement in handler.body:
            if isinstance(statement, ast.Raise):
                return True
            call = getattr(statement, "value", None)
            if (isinstance(statement, ast.Expr) and isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute) and call.func.attr == "exit"
                    and getattr(call.func.value, "id", None) == "sys"):
                return True
        return False

    def test_every_broad_handler_in_src_raises_again(self):
        import ast
        import pathlib

        src = pathlib.Path(__file__).resolve().parent.parent / "src"
        offenders = []
        for py in sorted(src.rglob("*.py")):
            module = str(py.relative_to(src))
            tree = ast.parse(py.read_text())
            # every node, with the function it is in, "<module>" outside any
            within = {}
            for function in ast.walk(tree):
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for node in ast.walk(function):
                        within[id(node)] = function.name
            for node in ast.walk(tree):
                where = (module, within.get(id(node), "<module>"))
                if where in self.ENDS_A_STOP:
                    continue
                if isinstance(node, ast.ExceptHandler):
                    broad = node.type is None or any(
                        name in self.BROAD for name in self._names(node.type))
                    if broad and not self._ends_the_run(node):
                        offenders.append(f"{module}:{node.lineno} in {where[1]}")
                elif (isinstance(node, ast.Call)
                        and getattr(node.func, "attr", getattr(node.func, "id", None)) == "suppress"
                        and any(name in self.BROAD for arg in node.args
                                for name in self._names(arg))):
                    offenders.append(f"{module}:{node.lineno} suppress in {where[1]}")
        assert not offenders, sorted(set(offenders))
