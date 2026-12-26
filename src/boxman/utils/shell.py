"""
Run the commands boxman starts: :func:`invoke.run`, with two defaults
changed.

``in_stream=False``
-------------------
Boxman's subprocess calls are all non-interactive — virsh, virt-clone,
qemu-img, docker compose, rsync, etc. Without ``in_stream=False``,
:class:`invoke.runners.Runner` tries to attach a stdin pump to
``sys.stdin``, which fails under any caller that captures stdin
(pytest's default output capture is the most common offender; CI
environments without a TTY are another). The failure modes vary:

- pytest runs the command successfully but crashes during teardown
  with ``OSError: pytest: reading from stdin while output is
  captured!``.
- CI jobs without a TTY deadlock waiting for stdin that never closes.

Defaulting ``in_stream=False`` disables the stdin pump. Interactive
callers (there are none today, but keep the override path open) can
still pass a non-False stream explicitly.

Added in a Phase 2.8 follow-up of the engineering review plan.

A Ctrl-C stops the command
--------------------------
invoke answers a Ctrl-C by writing ``\\x03`` to the command's stdin, waits
on, and returns the command's result as if nothing had happened: boxman
went on to its next step, and exited 0 (#294). Every command runs on
:class:`_StoppingLocal` instead, which stops it, and raises the
KeyboardInterrupt once it has ended.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from typing import Any

import invoke

#: the signals :func:`interrupt_on_signals` takes as a Ctrl-C
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)

#: What a command line puts before a program whose output boxman reads as
#: English text (virsh's states, labels and tables), so that it answers in
#: English whatever language the host and the user speak. ``C.UTF-8`` keeps
#: a name that is not ASCII as it is, where plain ``C`` would escape it; a
#: host without that locale is left in C, which is English too. An empty
#: ``LANGUAGE``, as gettext reads one unset: glibc 2.34 still translates
#: under ``LC_ALL=C.UTF-8`` when ``LANGUAGE`` names a language (Ubuntu sets
#: it), and ignores it only in plain C. Shell assignments, before any
#: ``sudo``: a sudoers rule names the program by its path, which ``sudo
#: env ...`` would not be, and sudo keeps both through its default
#: ``env_check``, values without ``%`` or ``/``.
ENGLISH = "LC_ALL=C.UTF-8 LANGUAGE="


class _Flag:
    """
    A flag that a signal handler sets: ``threading.Event`` without its lock.

    ``Event.set()`` and ``Event.clear()`` hold the Event's lock, which is
    not re-entrant, while Python can still run a signal handler on the main
    thread. The handlers here begin a stop, and so set the flag: one that
    ran while the main thread was itself inside either waited for a lock its
    own thread held, every later signal's handler behind it, and only a
    SIGKILL ended boxman (#311 review). The flag is one value, stored whole,
    and needs no lock; whoever waits for it looks again.
    """

    def __init__(self) -> None:
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def clear(self) -> None:
        self._set = False

    def wait(self, timeout: float) -> bool:
        """Whether it is set, or is within *timeout*."""
        deadline = time.monotonic() + timeout
        while not self._set and time.monotonic() < deadline:
            time.sleep(0.005)
        return self._set


#: set once a stop has begun in this process: by a Ctrl-C, by one of
#: STOP_SIGNALS, or by code that leaves on a KeyboardInterrupt while threads
#: of its own run commands (stop_commands). The KeyboardInterrupt reaches the
#: main thread alone: a runner on any other thread stops its command when
#: this is set, and starts no other, where a scan's reads, on threads of
#: their own, ran their commands to the end (#294 review). The main thread
#: clears it when it starts a command again, the stop being over
_STOPPING = _Flag()

#: whether that stop was asked for by one of STOP_SIGNALS, not by a Ctrl-C
#: at the terminal, which has reached a command in boxman's group itself
_stop_by_a_signal = False

#: set once that stop is hurried (hurry_commands): a runner on a thread
#: other than the main one then kills the command it is stopping, with no
#: more of its graces. Cleared with _STOPPING
_HURRY = _Flag()

#: how many commands the runners on threads other than the main one have
#: under way, which hurry_commands waits for: changed under the lock, by
#: those threads alone
_under_way = 0
_under_way_lock = threading.Lock()


def _on_main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


def _begin_stop(by_a_signal: bool = False) -> None:
    global _stop_by_a_signal
    if by_a_signal:
        _stop_by_a_signal = True
    _STOPPING.set()


def _end_stop() -> None:
    global _stop_by_a_signal
    _stop_by_a_signal = False
    _STOPPING.clear()
    _HURRY.clear()


def stop_commands() -> None:
    """Stop the commands that threads of this process are running, and have
    them start no more (#294 review).

    For code that leaves on a KeyboardInterrupt while threads of its own
    run commands (a scan's pool): the KeyboardInterrupt reaches the main
    thread alone. A Ctrl-C under :func:`interrupt_on_signals` does this
    already.
    """
    _begin_stop()


def hurry_commands(timeout: float) -> None:
    """Have the commands that other threads of this process are running
    killed now, and wait until none of them is left, or *timeout* seconds.

    For code that leaves at once while threads of its own are still
    stopping their commands (a scan's pool, on a second Ctrl-C): its
    threads end with boxman, and a runner that ends in the middle of a stop
    leaves its command running -- one that did not end on its SIGINT never
    has the SIGTERM or the SIGKILL, and with a terminal there is no guardian
    to end it (#311 review). Each runner sends its command the signals it
    has not had, the SIGKILL last, with no more of their graces: a scan's
    reads only read, and lose nothing by that. A thread that is running no
    command is not waited for.
    """
    _begin_stop()
    _HURRY.set()
    deadline = time.monotonic() + timeout
    while _under_way and time.monotonic() < deadline:
        time.sleep(0.01)


def _count_under_way(by: int) -> None:
    global _under_way
    with _under_way_lock:
        _under_way += by


#: the main thread's CtrlCsHeldBack, the innermost last
_HOLDING: list[CtrlCsHeldBack] = []


class CtrlCsHeldBack:
    """
    Within it, on the main thread, a Ctrl-C -- or a SIGTERM, SIGHUP or
    SIGQUIT -- under :func:`interrupt_on_signals` begins the stop there and
    then, as ever; its KeyboardInterrupt is not raised, but counted in
    ``taken``, for the code within to raise where it holds nothing. Entered
    again, it counts on.

    For the main thread's waits on threads of its own (a scan's pool): a
    KeyboardInterrupt raised in ``threading.Condition.__enter__`` once it has
    the lock leaves the lock held -- a future's, the pool's -- and the
    thread that needs it waits for good, and the main thread for that
    thread; one raised in ``ThreadPoolExecutor.shutdown`` can leave an item
    neither run nor cancelled (#311 review). Under another SIGINT handler,
    Python's own included, or off the main thread, where no signal is
    handled, it changes nothing: boxman runs under interrupt_on_signals.
    """

    def __init__(self) -> None:
        self.taken = 0

    def __enter__(self) -> CtrlCsHeldBack:
        if _on_main_thread():
            _HOLDING.append(self)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self in _HOLDING:
            _HOLDING.remove(self)


def _held_back() -> bool:
    """For a handler, once it has begun the stop: whether the main thread
    is within a :class:`CtrlCsHeldBack`, which then counts the Ctrl-C, and
    raises its KeyboardInterrupt itself."""
    if not _HOLDING:
        return False
    _HOLDING[-1].taken += 1
    return True


@contextlib.contextmanager
def _signals_held_back() -> Iterator[None]:
    """Within it, on the main thread, a SIGINT, or one of STOP_SIGNALS, is
    held back, and handled on the way out as if it came then, once however
    many came: for a moment in which a KeyboardInterrupt would leave
    something half done.

    Blocking it would not do: a command started here inherits the mask, so
    the SIGINT _stop() sends it stays pending, and another thread takes a
    SIGINT blocked here and has it raised here all the same. Only a Python
    handler is swapped, for another, which leaves a command's disposition as
    it was; an ignored signal, or one left to its default, raises nothing to
    hold back.
    """
    held_back: list[tuple[Any, ...]] = []
    swapped: dict[int, Any] = {}
    for number in (signal.SIGINT, *STOP_SIGNALS):
        previous = signal.getsignal(number)
        if not callable(previous):
            continue
        try:
            signal.signal(number, lambda *received: held_back.append(received))
        except ValueError:
            # not the main thread, which is where signals are handled anyway
            break
        swapped[number] = previous
    try:
        yield
    finally:
        # SIGINT's last: the others' handlers go through it, so nothing is
        # raised here before each is back
        for number, previous in reversed(swapped.items()):
            signal.signal(number, previous)
        if held_back:
            # for the default SIGINT handler, a KeyboardInterrupt
            number, frame = held_back[0]
            swapped[number](number, frame)


def _has_terminal() -> bool:
    """Whether this process has a controlling terminal."""
    try:
        os.close(os.open("/dev/tty", os.O_RDONLY))
    except OSError:
        return False
    return True


def _stat(pid: int) -> list[str] | None:
    """The fields of ``/proc/<pid>/stat`` after the program's name: the
    state first, the parent's PID second and the start time 20th; or None,
    for a process that is not there."""
    try:
        # the name, in parentheses, may hold either itself, and need not be
        # UTF-8: the kernel cuts it at 15 bytes, inside a character as well
        # (#311 review); it is not among the fields
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError, ValueError):
        return None
    return fields if len(fields) > 19 else None


def _children_listed() -> bool:
    """Whether the kernel lists each thread's children
    (``/proc/<pid>/task/<tid>/children``), as most do."""
    return os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children")


def _children(pid: int) -> list[int]:
    """The children of *pid*, from the lists of its threads."""
    found: list[int] = []
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return found
    for task in tasks:
        try:
            with open(f"/proc/{pid}/task/{task}/children", "rb") as listed:
                found.extend(int(each) for each in listed.read().split())
        except (OSError, ValueError):
            continue
    return found


def _tree(pid: int) -> dict[int, str]:
    """*pid*, and every process below it, each with its start time, which
    tells it from a process given its PID later. Walked down from *pid*
    through the kernel's lists of children; only where there are none, by
    reading every process (#311 review: a stop that did that on every tick
    took seconds of CPU).

    The kernel calls those lists reliable only while the children are
    stopped or frozen (proc(5)): a child that ends while one is read can
    leave another out of it, measured at 3 reads in 892,962 of a parent
    with three short-lived children, and 20 in 763,743 with forty. A
    process left out misses the signal being sent: on a scan's thread the
    next follow-up, 100 ms on, takes it for a new one; elsewhere it has the
    stop's next signal, if the stop gets that far (#311 review)."""
    if _children_listed():
        # each with the parent it was listed under: a PID listed, then
        # ended and given to another process, has another parent
        tree: dict[int, str] = {}
        walk: list[tuple[int, int | None]] = [(pid, None)]
        for each, parent in walk:
            fields = _stat(each)
            if fields and (parent is None or int(fields[1]) == parent):
                tree[each] = fields[19]
                walk.extend((child, each) for child in _children(each))
        return tree
    try:
        names = [int(name) for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        names = [pid]
    stats = {each: fields for each in names if (fields := _stat(each))}
    children: dict[int, list[int]] = {}
    for each, fields in stats.items():
        children.setdefault(int(fields[1]), []).append(each)
    found = [pid] if pid in stats else []
    for each in found:
        found.extend(children.get(each, ()))
    return {each: stats[each][19] for each in found}


def _running_now(members: dict[int, str]) -> dict[int, tuple[str, bytes]]:
    """*members*, each with what it runs now as well as its start time: a
    process that has exec'd another program is a new one to a stop -- a
    shell runs the last command of ``-c`` in its own place."""
    found = {}
    for pid, start in members.items():
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as cmdline:
                found[pid] = (start, cmdline.read())
        except OSError:
            continue
    return found


def _alive(pid: int, start: str) -> bool:
    """Whether the process that had *pid* at *start* is there, unreaped
    zombies aside."""
    fields = _stat(pid)
    return fields is not None and fields[19] == start and fields[0] != "Z"


def _kill_from_another_group(number: int, pids: list[int]) -> bool:
    """Send signal *number* to *pids*, from a short-lived process in a
    process group of its own; whether that process could be run.

    sudo passes on no signal that comes from the process group of whatever
    started it, taking it for one the terminal sent the whole group: sent
    from boxman's, which a command run with a terminal shares, a SIGTERM
    never reached the command sudo runs as root (#294 review).
    """
    try:
        subprocess.run(
            ["/bin/sh", "-c", 'kill -"$0" "$@"', str(int(number)), *map(str, pids)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


#: the guardian: a process in a group of its own that outlives boxman only
#: to end the commands boxman leaves behind. It reads "+<group>" for each
#: command group started and "-<group>" for each that ended. When the pipe
#: closes, boxman has gone, however it was killed, and each group still
#: there is sent SIGTERM, then SIGKILL the grace after
_GUARDIAN = r"""
import os, signal, sys, time
for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
    signal.signal(number, signal.SIG_IGN)
groups = set()
for line in sys.stdin.buffer:
    if line[:1] == b"+":
        groups.add(int(line[1:]))
    elif line[:1] == b"-":
        groups.discard(int(line[1:]))
def there(group):
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True
for number in (signal.SIGTERM, signal.SIGKILL):
    groups = set(filter(there, groups))
    for group in groups:
        try:
            os.killpg(group, number)
        except OSError:
            pass
    deadline = time.monotonic() + float(sys.argv[1])
    while number == signal.SIGTERM and any(map(there, groups)) and time.monotonic() < deadline:
        time.sleep(0.05)
"""

#: (the PID of the process it guards, the guardian's PID, the pipe to it),
#: or None
_guardian: tuple[int, int, int] | None = None
#: the groups this process has the guardian watch: a new guardian, started
#: in place of one that died, is told of each
_guarded: set[int] = set()
_guardian_lock = threading.Lock()
_guardian_warned = False


def _guard(group: int, on: bool) -> None:
    """Have this process's guardian watch *group*, or stop watching it.

    Without a terminal, a command runs in a process group of its own, so
    that sudo passes boxman's signals on to it: a SIGKILL, SIGHUP or SIGQUIT
    to boxman's group, which ended the command with boxman, no longer
    reached it, and it ran on alone (#294 review). A parent-death signal
    would reach the shell alone, not the rest of a compound command.
    """
    with _guardian_lock:
        if on:
            _guarded.add(group)
        else:
            _guarded.discard(group)
        line = b"%s%d\n" % (b"+" if on else b"-", group)
        for _attempt in range(2):
            pipe = _live_guardian()
            if pipe is None:
                return
            try:
                os.write(pipe, line)
                return
            except OSError:
                # it died: the next attempt starts another, told of every group
                _drop_guardian()


def _live_guardian() -> int | None:
    """The pipe to this process's guardian, started, or started again if it
    has died, on first use; None if it cannot be started now."""
    global _guardian, _guardian_warned
    if _guardian is not None:
        owner, pid, pipe = _guardian
        if owner == os.getpid():
            try:
                done = os.waitpid(pid, os.WNOHANG)[0]
            except ChildProcessError:
                done = pid
            if not done:
                return pipe
        _drop_guardian()
    started = _start_guardian()
    if started is None:
        if not _guardian_warned:
            _guardian_warned = True
            from boxman import log
            log.warning(
                "boxman could not start the helper that ends its commands if it is "
                "killed: a command run without a terminal may outlive a killed boxman")
        return None
    _guardian = (os.getpid(), *started)
    with contextlib.suppress(OSError):
        os.write(_guardian[2], b"".join(b"+%d\n" % group for group in _guarded))
    return _guardian[2]


def _drop_guardian() -> None:
    global _guardian
    if _guardian is not None:
        with contextlib.suppress(OSError):
            os.close(_guardian[2])
    _guardian = None


def _start_guardian() -> tuple[int, int] | None:
    """Start a guardian; return its PID and the pipe to it, or None."""
    if not sys.executable:
        return None
    read, write = os.pipe()
    try:
        pid = os.posix_spawn(
            sys.executable,
            [sys.executable, "-I", "-S", "-c", _GUARDIAN, str(_StoppingLocal.TERM_TIMEOUT)],
            os.environ,
            file_actions=[(os.POSIX_SPAWN_DUP2, read, 0),
                          (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                          (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0)],
            setpgroup=0)
    except (OSError, NotImplementedError):
        os.close(write)
        return None
    finally:
        os.close(read)
    return pid, write


def _forget_guardian() -> None:
    """In a forked child, as a worker is: its parent's guardian is not its
    own, and holding the pipe to it would keep it from seeing the parent
    go; nor are its parent's groups. The child starts a guardian of its own
    when it needs one. The lock is a new one, as another thread of the
    parent may have held it at the fork."""
    global _guardian, _guarded, _guardian_lock
    _guardian_lock = threading.Lock()
    _drop_guardian()
    _guarded = set()


os.register_at_fork(after_in_child=_forget_guardian)


def _forget_other_threads() -> None:
    """In a forked child: none of the threads that were running commands is
    in it, so none of their commands is under way there. The lock is a new
    one, as the guardian's is."""
    global _under_way, _under_way_lock
    _under_way_lock = threading.Lock()
    _under_way = 0


os.register_at_fork(after_in_child=_forget_other_threads)


class _StoppingLocal(invoke.runners.Local):
    """invoke's local runner, made to stop a command on a Ctrl-C.

    invoke answers a KeyboardInterrupt by writing ``\\x03`` to the command's
    stdin and waiting on: right for an editor or a REPL, but a command that
    does not read its stdin, as none boxman runs does, runs to its end, and
    the interrupt is lost (#227, #294). This runner stops the command: a
    SIGINT, then a SIGTERM and a SIGKILL for one still running after its
    grace; and raises the KeyboardInterrupt once it has ended.

    What is signalled depends on where the command runs. With no controlling
    terminal, it runs in a session, and so a process group, of its own, and
    every signal goes to that group: to each process of a compound command
    or a pipeline, not only to the shell, which does not pass a signal on.
    The guardian ends the group if boxman goes without stopping it. With a
    terminal, it stays in boxman's group: there it can prompt on the
    terminal, as sudo asking for a password does, where in a group of its
    own the prompt would stop it (SIGTTOU); and a Ctrl-C at the terminal
    reaches it directly. It is not sent that SIGINT a second time, which
    could cut its handling of the first short, unless the stop was asked for
    otherwise; the signals go to it and every process below it, from a
    process in another group, as sudo would pass on none from boxman's. A
    command run with ``pty=True`` leads a session of its own, as invoke
    starts it, and is stopped as a group.

    On a thread other than the main one, which no KeyboardInterrupt
    reaches, the runner stops its command once a stop has begun in the
    process (_STOPPING), and starts none after it; once that stop is hurried
    (:func:`hurry_commands`), it kills the command with no more of the
    graces.
    """

    #: how long a command has to end after its SIGINT, before its SIGTERM
    STOP_TIMEOUT = 10
    #: how long it then has to end, before it is killed. sudo passes a
    #: SIGTERM on to the command it runs as root, which boxman cannot kill
    TERM_TIMEOUT = 2
    #: how long a killed command's shell has to be reaped, before boxman
    #: leaves it (a process in an uninterruptible wait ends only with it)
    KILL_TIMEOUT = 5
    #: how often a command being stopped is looked at
    POLL = 0.02
    #: how often, on another thread, its processes that have not had the
    #: stop's signal are looked for (:meth:`_follow`)
    FOLLOW_EVERY = 0.1
    #: how long a runner on another thread, whose command died of SIGINT,
    #: waits for the stop the Ctrl-C begins on the main thread, which sets
    #: _STOPPING within a slice of a scan's wait (scan_pool.POLL_S)
    SIGINT_STOP_WAIT = 0.2

    def start(self, command: str, shell: str, env: dict[str, Any]) -> None:
        # invoke has the command only once Popen returns, and Popen forks,
        # then waits for the command's exec: a KeyboardInterrupt in between
        # left _stop() no command to stop, and the command ran on without
        # boxman (#278). So a SIGINT is held back until invoke has the
        # command, and handled then, and so is a signal interrupt_on_signals
        # takes as one
        if _STOPPING.is_set() and not _on_main_thread():
            # a stop has begun: no new command on a thread the
            # KeyboardInterrupt does not reach (#294 review)
            raise KeyboardInterrupt
        with _signals_held_back():
            self._start(command, shell, env)

    def start_timer(self, timeout: int) -> None:
        # a time limit is a thread too: see create_io_threads
        with _signals_held_back():
            super().start_timer(timeout)

    def create_io_threads(self) -> Any:
        # Thread.start() waits until the thread runs, on a Condition. A
        # KeyboardInterrupt raised there once the Condition had let go of
        # its lock became "RuntimeError: release unlocked lock", which run()
        # does not take for one: boxman ended with that, and the command ran
        # on without it. So the threads that read the command's output are
        # started here, a Ctrl-C held back, and not by invoke, next
        with _signals_held_back():
            made = super().create_io_threads()
            for thread in made[0].values():
                thread.start()
                thread.start = lambda: None
        return made

    def _start(self, command: str, shell: str, env: dict[str, Any]) -> None:
        #: the process group the command leads, or None: it is in boxman's
        self.group: int | None = None
        #: in boxman's group: each process signalled, by PID, with its start
        #: time; one below the shell is passed on to init when the shell dies
        self.signalled: dict[int, str] = {}
        #: for each signal of a stop, the processes it was sent to, by PID,
        #: with their start times and what they ran then
        self.sent: dict[int, dict[int, tuple[str, bytes]]] = {}
        #: the signals of a stop sent to the group again, once its shell had
        #: gone (:meth:`_follow`)
        self.swept: set[int] = set()
        if self.using_pty:
            # pty.fork() makes it a session leader, and so a group leader
            super().start(command, shell, env)
            self.group = self.pid
        elif _has_terminal():
            super().start(command, shell, env)
        else:
            # invoke's own Popen, in a session of its own: with no terminal,
            # there is none for the command to lose, or to prompt on
            self.process = subprocess.Popen(
                command, shell=True, executable=shell, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.PIPE, start_new_session=True)
            self.group = self.process.pid
        if self.group is not None:
            _guard(self.group, True)

    @property
    def process_is_finished(self) -> bool:
        # not Popen.poll(), as invoke asks: a KeyboardInterrupt raised there
        # just as it had taken its lock left the lock held, and every poll()
        # after it said the command was still running. The stop of a command
        # that had ended then waited out each of its graces, 17 seconds.
        # This holds nothing; the runner's own thread alone asks it
        if getattr(self, "_reaped", False):
            return True
        pid = self.pid if self.using_pty else self.process.pid
        try:
            ended, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            # reaped by the look a KeyboardInterrupt cut short: the status is
            # lost, and the run raises that KeyboardInterrupt. Or reaped
            # without boxman, with SIGCHLD ignored: 0, as Popen has it
            ended, status = pid, 0
        if not ended:
            return False
        if self.using_pty:
            self.status = status
        else:
            self.process.returncode = os.waitstatus_to_exitcode(status)
        self._reaped = True
        return True

    def send_interrupt(self, interrupt: KeyboardInterrupt) -> None:
        # invoke calls this from its wait for the command, and waits on
        # afterwards without a limit: stopping it here is what gives a
        # command that ignores its SIGINT a deadline (#244 review)
        _begin_stop()
        self.interrupted = True
        self._stop()

    def wait(self) -> None:
        # invoke's wait for the command, which on a thread other than the
        # main one also looks for a stop that has begun: the
        # KeyboardInterrupt reaches the main thread alone (#294 review)
        watch = not _on_main_thread()
        while not (self.process_is_finished or self.has_dead_threads
                   or getattr(self, "abandoned", False)):
            if self._lost_a_ctrl_c():
                raise KeyboardInterrupt
            if watch and _STOPPING.is_set() and not self.interrupted:
                self.interrupted = True
                # it may have started after the terminal's Ctrl-C, before
                # the main thread's handler set _STOPPING: it is sent the
                # SIGINT itself, and so is each process of it that appears
                # meanwhile (_follow); a scan's reads only read, and lose
                # nothing by that
                self.from_another_thread = True
                self._stop()
                continue
            time.sleep(self.input_sleep)

    def _lost_a_ctrl_c(self) -> bool:
        """Whether, on the main thread, a stop has begun since this command
        was run, and its KeyboardInterrupt never came: Python drops one
        raised while it frees an object with a weak reference to it, as it
        does the last command's threads when it makes the next one's. The
        handlers of :func:`interrupt_on_signals` begin the stop before they
        raise, so it shows here; one that :class:`CtrlCsHeldBack` counted is
        for the code there to raise."""
        return _STOPPING.is_set() and _on_main_thread() and not _HOLDING

    def _thread_join_timeout(self, target: Any) -> int | None:
        # once stopped, the command may have left a process holding its
        # output open, one sudo ran as root or one that left its group, and
        # invoke waited for it to end before it returned (#294 review)
        if getattr(self, "interrupted", False):
            return 1
        return super()._thread_join_timeout(target)

    def _started(self) -> bool:
        if self.using_pty:
            return getattr(self, "pid", None) is not None
        return getattr(self, "process", None) is not None

    def _ended(self) -> bool:
        """Whether the command has ended, and been reaped: its shell, and
        every other process of its group, or in boxman's, every process it
        was sent a signal in.

        Processes left in its group that boxman cannot signal are ones sudo
        ran as root, once sudo itself has gone: nothing more can reach them.
        """
        if not self.process_is_finished:
            return False
        if self.group is None:
            return not any(_alive(pid, start) for pid, start in self.signalled.items())
        try:
            os.killpg(self.group, 0)
        except (ProcessLookupError, PermissionError):
            return True
        return False

    def _members(self) -> dict[int, str]:
        """The command's processes now, each with its start time: its shell
        and every process below it, while the shell is there to find them
        by (once reaped, its PID may be another process's)."""
        if self.process_is_finished:
            return {}
        return _tree(self.pid if self.using_pty else self.process.pid)

    def _signal(self, number: int) -> None:
        # taken before the signal: a process forked meanwhile has it twice,
        # rather than not at all
        members = self._members()
        self.sent.setdefault(number, {}).update(_running_now(members))
        if self.group is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.group, number)
            return
        self.signalled.update(members)
        self._kill(number, [pid for pid, start in self.signalled.items()
                            if _alive(pid, start)])

    def _follow(self, number: int) -> None:
        """Send *number* to each process of the command that has not had
        it, one forked or exec'd since (#309): a child a shell forked as the
        signal reached it, which the shell, waiting for it, then left to
        finish; ``b`` of ``a; b``, once ``a`` has handled its SIGINT; or one a
        shell left behind as it died, in the command's group. For a runner on
        another thread, stopped as a stop began (:meth:`wait`): its command
        may have started after the Ctrl-C. A cleanup that a handler of the
        signal starts is a new process too, and has the signal, and one the
        group's last sweep finds has it a second time: a scan's reads, which
        these are, only read, and lose nothing by either. On the main thread
        a command's own cleanup is left to finish."""
        sent = self.sent.setdefault(number, {})
        new = {pid: running for pid, running in _running_now(self._members()).items()
               if sent.get(pid) != running}
        if new:
            sent.update(new)
            pids = [pid for pid, (start, _cmd) in new.items() if _alive(pid, start)]
            if self.group is None:
                self.signalled.update({pid: start for pid, (start, _cmd) in new.items()})
                self._kill(number, pids)
            else:
                for pid in pids:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, number)
        elif (self.group is not None and self.process_is_finished
                and number not in self.swept):
            # the shell has gone, and what it left in the group is no longer
            # below it: the group has the signal once more, once, and a
            # process that had it already has it a second time
            self.swept.add(number)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.group, number)

    @staticmethod
    def _kill(number: int, pids: list[int]) -> None:
        # from another group, for sudo; but a SIGKILL sudo cannot pass on,
        # and a helper that cannot be run must not leave a stop unended
        # (#294 review)
        if not pids or (number != signal.SIGKILL and _kill_from_another_group(number, pids)):
            return
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, number)

    def _wait(self, timeout: float, number: int) -> None:
        """Wait for the command to end, or *timeout*; on another thread,
        sending *number* to each of its processes that has not had it as it
        appears (:meth:`_follow`), and only until the stop is hurried
        (:func:`hurry_commands`)."""
        follow = getattr(self, "from_another_thread", False)
        other = not _on_main_thread()
        now = time.monotonic()
        deadline, followed = now + timeout, now
        while not self._ended() and time.monotonic() < deadline:
            if other and _HURRY.is_set():
                return
            if follow and time.monotonic() - followed >= self.FOLLOW_EVERY:
                followed = time.monotonic()
                self._follow(number)
            time.sleep(self.POLL)

    def _reap(self) -> None:
        """Wait for the command's shell, killed, to end; or KILL_TIMEOUT,
        and leave it, abandoned, which ends invoke's wait for it too."""
        deadline = time.monotonic() + self.KILL_TIMEOUT
        while not self.process_is_finished:
            if time.monotonic() >= deadline:
                self.abandoned = True
                return
            time.sleep(self.POLL)

    def _stop(self) -> None:
        """Stop the command, and wait for it to end (#227 review, #294).

        It is sent SIGINT; SIGTERM if it has not ended STOP_TIMEOUT later;
        and SIGKILL if it still has not TERM_TIMEOUT after that. One in
        boxman's group had the SIGINT from the terminal already, and is not
        sent another, unless one of STOP_SIGNALS asked for the stop, a
        worker's parent did, or the runner is on another thread; there, each
        signal also goes to every process of the command that has not had it
        as it appears (:meth:`_follow`). Another Ctrl-C, at any step, moves
        on to the next at once; on another thread, a stop that is hurried
        (:func:`hurry_commands`) waits at no step. Either way, the command
        has ended, and been reaped, when this returns.
        """
        if not self._started():
            return
        forward = (self.group is not None or _stop_by_a_signal
                   or getattr(self, "from_another_thread", False))
        steps = [(signal.SIGINT, forward, self.STOP_TIMEOUT),
                 (signal.SIGTERM, True, self.TERM_TIMEOUT)]
        step = 0
        while True:
            try:
                if self._ended():
                    return
                if step < len(steps):
                    number, send, timeout = steps[step]
                    step += 1
                    if send:
                        self._signal(number)
                    self._wait(timeout, number)
                    continue
                self._signal(signal.SIGKILL)
                self._reap()
                return
            except KeyboardInterrupt:
                # another Ctrl-C: no more of the SIGINT's grace, but still
                # to the end
                step = max(step, 1)

    def run(self, command: str, **kwargs: Any) -> invoke.runners.Result:
        self.interrupted = False
        other = not _on_main_thread()
        if other:
            # under way from here on, for hurry_commands
            _count_under_way(+1)
        else:
            # a command started again: the stop, if there was one, is over
            _end_stop()
        try:
            result = super().run(command, **kwargs)
        except invoke.exceptions.Failure as failure:
            # an UnexpectedExit, for one: a stopped command did not exit 0;
            # on another thread, one the terminal's Ctrl-C ended first
            if self.interrupted or self._lost_a_ctrl_c() or (not _on_main_thread() and (
                    _STOPPING.is_set() or self._stopped_by_a_ctrl_c(failure.result))):
                raise KeyboardInterrupt from None
            raise
        except KeyboardInterrupt:
            # one invoke did not pass on: it came after the command started,
            # or start() held it back until then, and before invoke began to
            # wait for it, so the command would run on without boxman
            if _on_main_thread():
                _begin_stop()
            self._stop()
            raise
        finally:
            try:
                # ended, or let go of (disown, asynchronous): not the guardian's
                if getattr(self, "group", None) is not None:
                    _guard(self.group, False)
            finally:
                if other:
                    _count_under_way(-1)
        if self.interrupted or self._lost_a_ctrl_c() or (
                not _on_main_thread() and self._stopped_by_a_ctrl_c(result)):
            raise KeyboardInterrupt
        return result

    def _stopped_by_a_ctrl_c(self, result: invoke.runners.Result) -> bool:
        """Whether *result*, on a thread other than the main one, is that of
        a command the terminal's Ctrl-C ended: it died of SIGINT, or its
        shell reports one that did, and the stop the Ctrl-C began on the
        main thread comes within SIGINT_STOP_WAIT. Its thread then starts no
        next command, which the Ctrl-C would not reach (#309). A command that
        merely exits 130 is no Ctrl-C, and no stop comes (#311 review)."""
        if getattr(result, "exited", None) not in (-signal.SIGINT, 128 + signal.SIGINT):
            return False
        return _STOPPING.wait(self.SIGINT_STOP_WAIT)


def stop_timeout() -> float:
    """The longest a command's stop waits on it, before it is killed."""
    return _StoppingLocal.STOP_TIMEOUT + _StoppingLocal.TERM_TIMEOUT


@contextlib.contextmanager
def interrupt_on_signals(worker: bool = False) -> Iterator[None]:
    """Within it, a SIGTERM, SIGHUP or SIGQUIT stops this process as a
    Ctrl-C does (#294).

    By default each ended boxman, or one of its worker processes, there and
    then, and the command it was running ran on alone: in a session of its
    own, a signal to boxman's group no longer reaches it either. Now the
    command is stopped, as on a Ctrl-C, and the KeyboardInterrupt raised;
    with a terminal, the command is sent the SIGINT the terminal did not
    send it. Another, during the stop, moves it on, as another Ctrl-C does.
    A *worker* is the exception: a Ctrl-C at the terminal reaches it as well
    as its parent, so the parent's SIGTERM finds it stopping its command
    already, and changes nothing then, where a second Ctrl-C would cut that
    stop short. A signal ignored on the way in, as SIGINT is in a script's
    background job, stays ignored, and the commands started inherit that, as
    they did. The handlers are Python ones, which commands do not inherit,
    and the ones found are put back on the way out. Off the main thread,
    where no signal is handled, it changes nothing. Within
    :class:`CtrlCsHeldBack`, the KeyboardInterrupt is left to the code
    there.
    """
    stopping = False

    def on_sigint(number: int, frame: Any) -> None:
        nonlocal stopping
        stopping = True
        _begin_stop()
        if not _held_back():
            signal.default_int_handler(number, frame)

    def on_stop_signal(number: int, frame: Any) -> None:
        nonlocal stopping
        if worker and stopping:
            return
        stopping = True
        _begin_stop(by_a_signal=True)
        # whatever handles SIGINT now: on_sigint, or, while a command starts,
        # the runner, which holds it back; with SIGINT ignored, this raises
        handler = signal.getsignal(signal.SIGINT)
        if callable(handler):
            handler(signal.SIGINT, frame)
        elif not _held_back():
            raise KeyboardInterrupt

    handlers = {signal.SIGINT: on_sigint, **{number: on_stop_signal for number in STOP_SIGNALS}}
    previous: dict[int, Any] = {}
    try:
        for number, handler in handlers.items():
            if signal.getsignal(number) is not signal.SIG_IGN:
                previous[number] = signal.signal(number, handler)
    except ValueError:
        # not the main thread: nothing was changed
        yield
        return
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


@contextlib.contextmanager
def default_stop_signals() -> Iterator[None]:
    """Within it, SIGTERM, SIGHUP and SIGQUIT are left to their defaults:
    for a program run in the foreground, attached to the terminal, whose
    session is the user's (``boxman ssh``, ``exec``, ``run``).

    Under :func:`interrupt_on_signals`, a SIGTERM to boxman raised a
    KeyboardInterrupt in ``subprocess.run``, which killed ssh a quarter of a
    second later, and left the terminal as ssh had set it, without echo
    (#294 review). Now boxman ends at once, as it did, and ssh, left to end
    on its own, puts the terminal back. One ignored on the way in stays
    ignored; the handlers found are put back on the way out.
    """
    previous: dict[int, Any] = {}
    try:
        for number in STOP_SIGNALS:
            if signal.getsignal(number) is not signal.SIG_IGN:
                previous[number] = signal.signal(number, signal.SIG_DFL)
    except ValueError:
        # not the main thread: nothing was changed
        yield
        return
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


#: stop_workers() could not change SIGINT (not the main thread)
_NOT_SWAPPED = object()


def stop_workers(processes: Iterable[Any], slack: float = 5) -> None:
    """Stop worker processes, which run :func:`interrupt_on_signals`, and
    reap them (#294).

    Each is sent SIGTERM, a Ctrl-C to it: the command it is running is
    stopped before it exits. One still there once a command's whole stop
    could have run, and *slack* seconds more, is killed. Another Ctrl-C
    meanwhile is ignored here, as the workers are to be stopped either way;
    a terminal's reaches them too, and hurries their stops.
    """
    started = [process for process in processes if process.pid is not None]
    try:
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        previous = _NOT_SWAPPED
    try:
        for process in started:
            if process.is_alive():
                process.terminate()
        deadline = time.monotonic() + stop_timeout() + slack
        for process in started:
            process.join(max(0.0, deadline - time.monotonic()))
            if process.is_alive():
                process.kill()
                process.join()
    finally:
        if previous is not _NOT_SWAPPED:
            signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)


#: invoke's own run(). The test suite stubs the commands boxman runs by
#: putting a stand-in in its place, as run() called it before it had a
#: runner of its own: a stand-in there still has every command
_INVOKE_RUN = invoke.run


def _run(command: str, **kwargs: Any) -> invoke.runners.Result:
    # lazy: without it, invoke reads /etc/invoke.yaml and ~/.invoke.yaml, so
    # a user's run.warn there turned every failing command into a success.
    config = invoke.Config(overrides={"runners": {"local": _StoppingLocal}},
                           lazy=True)
    return invoke.Context(config).run(command, **kwargs)


def run_stoppable(command: str, **kwargs: Any) -> invoke.runners.Result:
    """
    :func:`run`, with *command* a single program and its arguments, which
    the shell is told to ``exec``.

    Every command boxman runs is stopped by a Ctrl-C now (#294); this was
    the one that was, before (#227). The ``exec`` keeps the shell from
    staying between boxman and the program, as a shell does whenever it has
    something to do afterwards, an EXIT trap from a ``BASH_ENV`` file for
    one: the result is the program's own.
    """
    kwargs.setdefault("in_stream", False)
    return _run(f"exec {command}", **kwargs)


def run(command: str, **kwargs: Any) -> invoke.runners.Result:
    """
    Run *command* via :func:`invoke.run`, defaulting ``in_stream=False``,
    on a runner that stops *command* on a Ctrl-C and raises the
    KeyboardInterrupt (see :class:`_StoppingLocal`).

    The signature is intentionally narrower than ``invoke.run`` — it
    accepts the same kwargs and passes them straight through; ``in_stream``
    defaults to ``False`` and can be overridden by passing a different
    value explicitly.

    Prefer this over ``invoke.run`` and ``from invoke import run`` in
    new code so the library stays test-framework- and CI-friendly.
    """
    kwargs.setdefault("in_stream", False)
    if invoke.run is not _INVOKE_RUN:
        return invoke.run(command, **kwargs)
    return _run(command, **kwargs)
