"""
Shared pytest fixtures and helpers for the boxman test suite.

Fixtures:

    private_tempdir  — points :mod:`tempfile` at a directory of the test's
                       own, for a test that checks what it left behind there.
    captured_logs    — thin wrapper around pytest's ``caplog`` that attaches
                       to boxman's module-level ``log`` singleton, so tests
                       can assert on what the code logged.
    host_commands    — the fake ``docker``, ``virsh`` and ``sudo`` every test
                       outside the integration tier runs against (see
                       :class:`HostCommandGuard`), for a test that calls them
                       on purpose.
    fake_shell       — the commands boxman runs, answered by the test and
                       kept for it to read back; one it gave no answer for
                       fails it (see ``fakes/shell.py``).

Tiers:

    A test that names none of ``unit``, ``smoke``, ``integration`` and
    ``slow`` is marked ``unit`` when it is collected (see
    :func:`pytest_collection_modifyitems`).

Helpers (plain importable functions, not fixtures):

    make_bare_manager — a ``BoxmanManager`` built via ``__new__`` (constructor
                       bypassed, so no config files are loaded) with an
                       in-memory config dict and a mocked logger, for unit
                       tests that exercise manager methods in isolation.
    project_context   — what a session or a ``Network`` is told of its
                       project, for a test with no manager to ask.
    _result           — what a mocked command returns: an ``invoke.Result``
                       stand-in with ``stdout``, ``stderr``, ``ok``,
                       ``failed`` and ``return_code``.
    _run_cli          — run boxman's ``main()`` with an argv and return its
                       exit code.
"""

from __future__ import annotations

import itertools
import logging
import os
import shlex
import shutil
import site
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from boxman.config_cache import BoxmanCache
from boxman.manager import BoxmanManager
from boxman.project_context import ProjectContext
from boxman.providers.libvirt import disk_cleanup, revert_locks, session
from boxman.runtime import create_runtime
from boxman.utils import shell as boxman_shell
from fakes.shell import CALL_FAILED, fake_shell  # noqa: F401  (a fixture)

# ---------------------------------------------------------------------------
# Captured logs — attach caplog to boxman's module-level singleton
# ---------------------------------------------------------------------------

@pytest.fixture
def captured_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """
    Configure ``caplog`` to capture records from the ``boxman`` logger.

    The boxman package exposes a module-level ``log`` (see
    ``src/boxman/__init__.py`` → ``loggers/logger.py``) with
    ``propagate = False``, which means pytest's default ``caplog`` misses
    its records. This fixture re-enables propagation for the duration of
    the test so assertions against log output work.
    """
    boxman_logger = logging.getLogger("boxman")
    previous_propagate = boxman_logger.propagate
    boxman_logger.propagate = True
    caplog.set_level(logging.DEBUG, logger="boxman")
    try:
        yield caplog
    finally:
        boxman_logger.propagate = previous_propagate


# ---------------------------------------------------------------------------
# boxman's per-user cache dir — never the real one
# ---------------------------------------------------------------------------

_cache_dirs = itertools.count()


@pytest.fixture(autouse=True)
def _private_boxman_cache_dir(tmp_path_factory: pytest.TempPathFactory,
                              monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Point boxman's per-user cache dir (``~/.config/boxman/cache``) at a
    directory of this test's own, not created until something writes there.

    A VM teardown records there where it saved its inventory (#208), and a
    registered project lands there too; neither may reach the real one, nor
    leak from one test into the next. Tests that patch
    ``DEFAULT_CACHE_DIR`` themselves still win.
    """
    monkeypatch.setattr(
        "boxman.config_cache.DEFAULT_CACHE_DIR",
        str(tmp_path_factory.getbasetemp() / "boxman-cache"
            / str(next(_cache_dirs))))


# ---------------------------------------------------------------------------
# HOME — never the real one, outside the integration tier
# ---------------------------------------------------------------------------

#: Where this interpreter's user site-packages are, taken while ``HOME`` is
#: still the real one: a Python a test starts has to find the same packages.
_USER_BASE = site.getuserbase() if site.ENABLE_USER_SITE else None


class Homes:
    """
    An empty ``HOME`` of its own for every test that is not marked
    ``integration``, and an ``XDG_CONFIG_HOME`` inside it.

    boxman keeps its app config in ``~/.config/boxman/boxman.yml``, and
    writes a default one where there is none. Against the real ``HOME``, a
    test that ran a command without ``--boxman-conf`` read the developer's
    file, and passed or failed by what was in it; on a machine without one
    it left one behind, whose ``virsh_cmd`` was the fake of
    :class:`HostCommandGuard`. ``invoke`` reads ``~/.invoke.yaml`` for every
    command it runs, too.

    The ``HOME`` is set before any of the test's fixtures is set up, and put
    back after the last of them is torn down, as the fakes of
    :class:`HostCommandGuard` are. A function-scoped fixture set it once,
    which was too late for the class- and module-scoped fixtures of the
    same test: pytest sets those up first, so they ran under the ``HOME``
    of the process and the test's body under another.

    So a class- or module-scoped fixture is set up under the ``HOME`` of the
    test that is first to ask for it, never under the real one. It is still
    shared: the next test that uses it has a ``HOME`` of its own, and what
    the fixture kept under ``~`` is not there. A fixture wider than a test
    keeps its files under ``tmp_path_factory``.

    A test of the integration tier keeps the ``HOME`` it was started with,
    from the setup of its widest fixture to that fixture's teardown. That
    tier provisions real VMs and containers through ``~/workspaces``,
    ``~/boxman-templates`` and ``~/.cache/boxman``, on a machine made to be
    thrown away, and its tests find what a fixture provisioned by expanding
    the same ``~``.

    A test that sets ``HOME`` itself keeps its own.
    """

    #: what a test is given, or keeps as its interpreter had it
    NAMES = ("HOME", "XDG_CONFIG_HOME", "PYTHONUSERBASE")

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="boxman-tests-home-"))
        self._made = itertools.count()
        self._replaced: dict[str, str | None] | None = None

    def enter(self) -> Path:
        """Give the test that is about to be set up a ``HOME`` of its own."""
        self.leave()
        home = self.root / str(next(self._made))
        home.mkdir()
        self._replaced = {name: os.environ.get(name) for name in self.NAMES}
        os.environ["HOME"] = str(home)
        os.environ["XDG_CONFIG_HOME"] = str(home / ".config")
        if _USER_BASE is not None and "PYTHONUSERBASE" not in os.environ:
            os.environ["PYTHONUSERBASE"] = _USER_BASE
        return home

    def leave(self) -> None:
        """Put back what :meth:`enter` replaced, if it replaced anything."""
        if self._replaced is None:
            return
        replaced, self._replaced = self._replaced, None
        for name, value in replaced.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


_HOMES = pytest.StashKey[Homes]()


@pytest.fixture(autouse=True)
def _revert_locks_on_a_clock_of_their_own(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Give the revert locks (#303) a clock of this test's own, which moves
    on when they wait on it: a restore stamps its lock with the next whole
    second, and the next restore of a VM booted from the same ISO waits for
    it -- up to a second of real time per restore, in a test that restores
    a VM several times. Tests that patch ``_now`` and ``_wait`` themselves
    still win.
    """
    now = [time.time()]

    def wait(seconds: float) -> None:
        now[0] += max(seconds, 0.0)

    monkeypatch.setattr(revert_locks, "_now", lambda: now[0])
    monkeypatch.setattr(revert_locks, "_wait", wait)


@pytest.fixture(autouse=True)
def _no_scan_failure_from_another_test() -> None:
    """
    Start each test with no in-use scan failure on record in its thread
    (``disk_cleanup.last_scan_failure``): one a previous test's scan left
    there would be named by a caller this test hands a failed scan of its
    own making. Nor warned of already (``session._NAMED``): each test is a
    command of its own, and one a previous test warned of would only reach
    the debug log.
    """
    disk_cleanup.record_scan_failure(None)
    session._NAMED.clear()


# ---------------------------------------------------------------------------
# docker, virsh and sudo — for the integration tier only
# ---------------------------------------------------------------------------

class HostCommandGuard:
    """
    Fakes of the commands that act on this machine, first on ``PATH`` around
    every test that is not marked ``integration``.

    ``docker`` and ``virsh`` reach its container runtime and its libvirt.
    Default-tier tests used to run both unmocked, so they passed or failed
    depending on the host. Some went further: on a machine with a boxman
    container under the default name, four would have stopped it and copied
    state out of it, and one would have written disk records into any domain
    named ``vm01`` (#214). ``sudo`` is here because it resets ``PATH``, so
    ``sudo docker`` or ``sudo virsh`` would bypass the other two.

    A fake runs nothing: it records the call and exits 1. A test that made a
    call fails at teardown, listing the calls. The fakes go on ``PATH``
    before any of the test's fixtures are set up, so a call from a module-
    or class-scoped fixture is caught too, and every subprocess the test
    starts inherits them. Collection happens before any test and is not
    guarded: two integration modules ask ``docker compose version`` there
    to decide their skips, which only reads the client's version.
    """

    COMMANDS = ("docker", "virsh", "sudo")

    #: A fake. ``{name}`` is the command, ``{log}`` the file it records to.
    FAKE = (
        "#!/bin/sh\n"
        "printf '{name} %s\\n' \"$*\" >>{log}\n"
        "echo 'boxman tests: {name} is for the integration tier only; this "
        "call was not run (tests/conftest.py)' >&2\n"
        "exit 1\n"
    )

    def __init__(self) -> None:
        self.bindir = Path(tempfile.mkdtemp(prefix="boxman-tests-bin-"))
        self.log = self.bindir / "calls.log"
        for name in self.COMMANDS:
            fake = self.bindir / name
            fake.write_text(self.FAKE.format(
                name=name, log=shlex.quote(str(self.log))))
            fake.chmod(0o755)
        self._saved_path: str | None = None
        self._installed = False

    def install(self) -> None:
        """Put the fakes first on ``PATH``, with no calls recorded yet."""
        self.take()
        self._saved_path = os.environ.get("PATH")
        os.environ["PATH"] = os.pathsep.join(
            [str(self.bindir), self._saved_path or os.defpath])
        self._installed = True

    def uninstall(self) -> list[str]:
        """Restore ``PATH``, and return the calls made since :meth:`install`."""
        if not self._installed:
            return []
        self._installed = False
        if self._saved_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self._saved_path
        return self.take()

    def take(self) -> list[str]:
        """The calls recorded so far, which are then forgotten."""
        try:
            calls = self.log.read_text().splitlines()
        except FileNotFoundError:
            return []
        self.log.unlink()
        return calls


_HOST_COMMANDS = pytest.StashKey[HostCommandGuard]()


# ---------------------------------------------------------------------------
# the shell's stop, which outlives the test that began it
# ---------------------------------------------------------------------------

def _stop_left_on() -> list[str]:
    """
    What of the shell's stop is still on (``boxman.utils.shell``), by name,
    and end it.

    A stop begins with a Ctrl-C or a stop signal under
    ``interrupt_on_signals``, with ``stop_commands()`` or with
    ``hurry_commands()``, and ends when the main thread next runs a command.
    A test whose commands are faked runs none, so the stop it began is still
    on for the tests after it. There a command started on any thread but the
    main one raises ``KeyboardInterrupt``, which no test expects and which
    ends the session: ``tests/test_in_use_scan_pool.py`` followed by
    ``tests/test_in_use_scan_named.py`` ended that way, and the other order
    passed.
    """
    left = [name for name, on in (
        ("_STOPPING", boxman_shell._STOPPING.is_set()),
        ("_HURRY", boxman_shell._HURRY.is_set()),
        ("_stop_by_a_signal", boxman_shell._stop_by_a_signal)) if on]
    if left:
        boxman_shell._end_stop()
    return left


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_HOST_COMMANDS] = HostCommandGuard()
    config.stash[_HOMES] = Homes()


def pytest_unconfigure(config: pytest.Config) -> None:
    homes = config.stash.get(_HOMES, None)
    if homes is not None:
        # as for the guard below: a session aborted mid-test left it entered
        try:
            homes.leave()
        finally:
            shutil.rmtree(homes.root, ignore_errors=True)
    guard = config.stash.get(_HOST_COMMANDS, None)
    if guard is not None:
        # A session aborted mid-test (Ctrl-C, ``pytest.exit()``) skips that
        # test's teardown hook, so the guard can still be installed here:
        # restore ``PATH`` before deleting the fakes it would lead with.
        try:
            guard.uninstall()
        finally:
            shutil.rmtree(guard.bindir, ignore_errors=True)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item):
    # before the item's fixtures, which the inner hooks set up: the class-
    # and module-scoped ones this item is the first to ask for included
    if item.get_closest_marker("integration") is None:
        item.config.stash[_HOST_COMMANDS].install()
        item.config.stash[_HOMES].enter()
    left = _stop_left_on()
    if left:
        pytest.fail(
            "the shell's stop was on before this test began "
            f"(boxman.utils.shell: {', '.join(left)}), and no test left it "
            "on: each is checked as it ends. Something outside a test began "
            "it: a module as it was imported, or a thread a test left "
            "running. It was ended here.", pytrace=False)
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    try:
        return (yield)
    finally:
        # after the item's fixtures are torn down, which may run them too
        item.config.stash[_HOMES].leave()
        calls = item.config.stash[_HOST_COMMANDS].uninstall()
        left = _stop_left_on()
        wrong = []
        if calls:
            wrong.append(
                "this test ran docker, virsh or sudo outside the integration "
                "tier. Each call below reached a fake and ran nothing; the "
                "real command acts on this machine's containers, its "
                "libvirt, or as root (#214). Mock it, or mark the test "
                "'integration':\n    " + "\n    ".join(calls))
        if left:
            wrong.append(
                "this test left the shell's stop on (boxman.utils.shell: "
                f"{', '.join(left)}). It begins with a Ctrl-C or a stop "
                "signal under interrupt_on_signals, with stop_commands() or "
                "with hurry_commands(), and ends when the main thread next "
                "runs a command, which a test with a fake shell never does. "
                "While it is on, a command started on any other thread "
                "raises KeyboardInterrupt, so a later test that runs one "
                "ends the session. End it in the test, in a finally: "
                "shell._end_stop(). It was ended here, for the tests after "
                "this one.")
        if wrong:
            pytest.fail("\n\n".join(wrong), pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    # for the fake_shell fixture, torn down after the test's own call
    report = yield
    if report.when == "call":
        item.stash[CALL_FAILED] = report.failed
    return report


@pytest.fixture
def host_commands(request: pytest.FixtureRequest) -> HostCommandGuard:
    """
    The guard, for a test that runs a fake on purpose: it takes its calls
    back with :meth:`HostCommandGuard.take` before teardown.
    """
    return request.config.stash[_HOST_COMMANDS]


# ---------------------------------------------------------------------------
# Tiers — a test that names none is a unit test
# ---------------------------------------------------------------------------

#: The tiers. ``regression`` is not one: it says why a test exists, and goes
#: with any of them.
TIERS = ("unit", "smoke", "integration", "slow")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config,
                                  items: list[pytest.Item]) -> None:
    """
    Mark ``unit`` every collected test that names no tier.

    ``-m unit`` then selects every fast test, whether or not its file says
    ``pytestmark = pytest.mark.unit``, and ``-m 'not unit'`` only the smoke,
    integration and slow ones. The default selection (``not slow and not
    integration``) is the same with or without this.

    ``tryfirst``, because pytest applies ``-m`` in its own hook of this
    name, which has to see the marker.
    """
    for item in items:
        if not any(item.get_closest_marker(tier) for tier in TIERS):
            item.add_marker(pytest.mark.unit)


# ---------------------------------------------------------------------------
# Bare manager — the BoxmanManager.__new__ bypass shared by unit tests
# ---------------------------------------------------------------------------

def make_bare_manager(config: dict[str, Any] | None = None,
                      session: Any = None) -> BoxmanManager:
    """
    Return a bare ``BoxmanManager`` with an in-memory config dict.

    The constructor is bypassed (``__new__`` only), so no config files are
    loaded and no provider/runtime is created; only the attributes unit
    tests rely on are populated: ``config``, ``config_path`` (None), a
    mocked ``logger``, ``_netlab`` (None), the ``local`` runtime a manager
    starts with, under no app config, and a projects cache, as the
    constructor makes it (nothing is read or written until it is asked).
    Callers set any further attributes on the returned instance as needed.

    *session*, when given, becomes the manager's session the way a test
    installs one by hand, ``mgr.provider = session``: the setter also
    registers it for the project's primary provider type, so
    ``session_for_cluster`` and ``session_for_vm`` resolve to it. Without
    one the manager has no session at all, not even a ``None``.
    """
    mgr = BoxmanManager.__new__(BoxmanManager)
    mgr.config = config
    mgr.config_path = None
    mgr.logger = MagicMock()
    mgr._netlab = None
    mgr.app_config = None
    mgr.runtime = 'local'
    mgr.cache = BoxmanCache()
    if session is not None:
        mgr.provider = session
    return mgr


def project_context(project: str | None = "demo", *,
                    config_path: str | None = None,
                    runtime_name: str = "local",
                    cache: Any = None) -> ProjectContext:
    """
    The :class:`ProjectContext` a session or a ``Network`` is given, for a
    test that has no manager to ask for one (``manager.project_context()``).

    The runtime is a real one of that name. The cache is a mock unless one is
    given: set what it holds with ``context.cache.projects = {...}``.
    """
    return ProjectContext(
        project=project, config_path=config_path, runtime_name=runtime_name,
        runtime=create_runtime(runtime_name),
        cache=MagicMock(name="BoxmanCache") if cache is None else cache)


# ---------------------------------------------------------------------------
# What a mocked command returns, and running the CLI in-process
# ---------------------------------------------------------------------------

def _result(stdout: str = "", ok: bool = True, stderr: str = "",
            return_code: int = 0) -> MagicMock:
    """
    What a mocked ``virsh``, ``qemu-img`` or shell call returns: a stand-in
    for an ``invoke.Result``.

    ``return_code`` does not follow *ok*: it is 0 unless given. Test files
    whose own ``_result`` differs (*ok* as the first argument, a return code
    derived from *ok*, or no ``return_code`` or ``failed`` at all, which then
    read as truthy mocks) keep theirs: the code under test can tell.
    """
    r = MagicMock(name="invoke.Result")
    r.stdout = stdout
    r.stderr = stderr
    r.ok = ok
    r.failed = not ok
    r.return_code = return_code
    return r


def _run_cli(argv: list[str]) -> int:
    """
    Run boxman's ``main()`` with *argv* and return its exit code.

    ``main()`` ends in ``sys.exit(N)`` rather than returning, so the code is
    taken from the ``SystemExit``. One that carries no integer counts as 0:
    argparse's ``--help`` exits that way.
    """
    # imported here, so that loading conftest does not load the CLI
    from boxman.scripts.app import main

    with patch.object(sys, "argv", ["boxman"] + argv):
        try:
            main()
            return 0
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0


# ---------------------------------------------------------------------------
# What `virsh list` prints — for mocked virsh calls
# ---------------------------------------------------------------------------

def domain_uuid(name: str) -> str:
    """A stable UUID for the test domain *name*."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"libvirt-domain:{name}"))


#: what libvirt's German catalogue makes of the words of ``virsh list``,
#: as a host with its translations installed prints them
#: (/usr/share/locale/de/LC_MESSAGES/libvirt.mo)
GERMAN = {"shut off": "ausgeschaltet", "running": "laufend",
          "paused": "pausiert", "State": "Status"}


def in_german(text: str) -> str:
    """*text*, the words of :data:`GERMAN` in German."""
    for english, german in GERMAN.items():
        text = text.replace(english, german)
    return text


def net_info(active: bool) -> tuple[str, str]:
    """
    What ``virsh net-info default`` prints for a network that is *active*
    or not: in English, and on a host whose language is German (libvirt's
    own catalogue, ``de/LC_MESSAGES/libvirt.mo``).
    """
    rows = [("Name:", "Name:", "default"),
            ("UUID:", "UUID:", "0c1b2a3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"),
            ("Active:", "Aktiv:", ("yes", "ja") if active else ("no", "nein")),
            ("Persistent:", "Bleibend:", ("yes", "ja")),
            ("Autostart:", "Automatischer Start:", ("yes", "ja")),
            ("Bridge:", "Brücke:", "virbr0")]

    def table(german: bool) -> str:
        lines = []
        for english, translated, value in rows:
            if isinstance(value, tuple):
                value = value[german]
            label = translated if german else english
            lines.append(f"{label:<15} {value}")
        return "\n".join(lines) + "\n\n"
    return table(False), table(True)


def german_host_env(bindir: Path) -> dict[str, str]:
    """
    This process's environment as a host whose language is German gives it
    (``LANG`` and ``LANGUAGE`` German, no ``LC_*``), with *bindir* first on
    ``PATH``: for a script boxman ships, run with :func:`german_virsh`.
    """
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LC_")}
    env.update(LANG="de_DE.UTF-8", LANGUAGE="de_DE:de",
               PATH=os.pathsep.join([str(bindir), os.environ["PATH"]]))
    return env


def german_virsh(bindir: Path, answers: dict) -> Path:
    """
    A stand-in ``virsh`` in *bindir*, for a script boxman ships that runs
    virsh itself. It answers as virsh does on a host whose language is
    German, unless glibc would give it English: ``LC_ALL=C``, or
    ``LC_ALL=C.UTF-8`` with ``LANGUAGE`` empty or unset (glibc still
    translates by ``LANGUAGE`` under C.UTF-8). *answers* maps a sub-command
    to its ``(english, german)`` output, or ``(english, german, exit
    code)``; any other prints nothing. Returns the file each call is logged
    to, one line each: ``LC_ALL|LANGUAGE|arguments``, ``unset`` for a
    variable that is not set. Put *bindir* first on the script's ``PATH``
    (:func:`german_host_env`).
    """
    bindir.mkdir(parents=True, exist_ok=True)
    log = bindir / "virsh.log"
    arms = []
    for sub, (english, german, *code) in answers.items():
        arms.append(
            f"    {shlex.quote(sub)})\n"
            f"        if [ $lang = en ]; then printf '%s' {shlex.quote(english)}\n"
            f"        else printf '%s' {shlex.quote(german)}; fi\n"
            f"        exit {code[0] if code else 0} ;;\n")
    stand_in = bindir / "virsh"
    stand_in.write_text(
        "#!/bin/sh\n"
        'case "${LC_ALL-}" in\n'
        "    C|POSIX) lang=en ;;\n"
        '    C.UTF-8|C.utf8) if [ -n "${LANGUAGE-}" ]; then lang=de;'
        " else lang=en; fi ;;\n"
        "    *) lang=de ;;\n"
        "esac\n"
        "printf '%s|%s|%s\\n' \"${LC_ALL-unset}\" \"${LANGUAGE-unset}\" \"$*\""
        f" >>{shlex.quote(str(log))}\n"
        "while [ $# -gt 0 ]; do\n"
        '    case "$1" in -c|--connect) shift 2 ;; -*) shift ;; *) break ;; esac\n'
        "done\n"
        'case "${1-}" in\n' + "".join(arms) + "esac\n")
    stand_in.chmod(0o755)
    return log


def virsh_in_english(call) -> bool:
    """
    Whether the fake shell's *call* reaches virsh in English: its line
    sets ``LC_ALL=C.UTF-8`` for it and empties ``LANGUAGE``, which glibc
    would otherwise translate by even then. A ``when=`` that is not this
    answers a host whose libvirt speaks German.
    """
    return (call.assigned.get("LC_ALL") == "C.UTF-8"
            and call.assigned.get("LANGUAGE") == "")


def domain_listing(args: tuple, *domains: str | tuple[str, str]) -> str:
    """
    What ``virsh list`` prints for *domains* when called with *args*, as
    virsh words it by the flags it is given: a ``<uuid> <name>`` line each
    for ``--uuid --name``, a UUID each for ``--uuid`` alone, a name each for
    ``--name`` alone, and its table for neither. A domain is its name, whose
    UUID is :func:`domain_uuid`'s, or a ``(uuid, name)`` pair — a domain
    listed under a name that is not its first, or a new domain under an
    old name.
    """
    pairs = [domain if isinstance(domain, tuple)
             else (domain_uuid(domain), domain) for domain in domains]
    if "--uuid" in args and "--name" in args:
        lines = [f"{uid} {name}" for uid, name in pairs]
    elif "--uuid" in args:
        lines = [uid for uid, _name in pairs]
    elif "--name" in args:
        lines = [name for _uid, name in pairs]
    else:
        lines = [" Id   Name   State", "-" * 22] + [
            f" {n}    {name}   running" for n, (_uid, name) in enumerate(pairs, 1)]
    return "".join(f"{line}\n" for line in lines)


# ---------------------------------------------------------------------------
# tempfile's directory — one of the test's own
# ---------------------------------------------------------------------------

@pytest.fixture
def private_tempdir(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Point :mod:`tempfile` at a directory of this test's own, so a check for
    what the test left under ``tempfile.gettempdir()`` sees only its own.

    Against the machine's temp dir, such a check also saw another suite
    running on the same machine at the same moment, which made the same
    staging directories and removed them a moment later (#231).
    """
    monkeypatch.setattr("tempfile.tempdir",
                        str(tmp_path_factory.mktemp("tempdir")))
