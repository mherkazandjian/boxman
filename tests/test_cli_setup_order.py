"""
What every sub-command is given before its handler runs, in order, and how
the command ends: whether ``main()`` returns to its caller or raises
``SystemExit``, and with which code, when all goes well and when one of
those steps fails.

``main()`` is run in-process for each sub-command, with the handler replaced
by a recorder. Every step on the way to it is recorded as it is entered: the
manager and what building it does, the app config, the runtime being named,
made, bound, prepared and started, the sessions. A step that fails is the
last one recorded.

The first half is a table: each handler has one of ten *shapes* (the steps
it gets when all goes well), and each *scenario* (no ``conf.yml``, an unknown
runtime, a provider that is refused, ...) says where a shape stops and what
the user is told. The second half pins, one test each and by name, the
differences between sub-commands that are easy to lose, and the oddities
that are kept on purpose until a change of their own fixes them.

Every test has a ``HOME`` of its own, so the real ``~/.config/boxman`` is
neither read nor created. Nothing reaches docker or libvirt: the docker
runtime's start-up, the workdir preparation and the session factory are
replaced.
"""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import logging
import os
import shutil
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import boxman
import boxman.manager as manager_module
from boxman.config_cache import BoxmanCache
from boxman.exceptions import ConfigError, RuntimeUnavailable
from boxman.manager import BoxmanManager
from boxman.project_context import ProjectContext
from boxman.providers import PROVIDERS
from boxman.providers.libvirt.import_image import ImageImporter
from boxman.providers.session_base import SessionConfigMixin
from boxman.runtime.base import RuntimeBase
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.scripts import app, cli_parser
from fakes.sessions import session_double

# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

LIBVIRT = """
project: pairs
provider:
  libvirt:
    use_sudo: false
workspace:
  path: {ws}
tasks:
  hello:
    description: say hello
    command: echo hello
# a lab for the netlab verbs' own checks; netlab ssh is given "value" for the
# node it requires
containerlab:
  lab_name: lab1
  topology:
    nodes:
      value:
        kind: linux
clusters:
  c1:
    workdir: {ws}/c1
    base_image: some-template
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
      mgmt:
        network: 10.77.0.0/24
    vms:
      vm01:
        hostname: vm01
        network_adapters:
          - network_source: mgmt
      # an install to declare done, for finish-install's own check
      vm02:
        boot_order: [cdrom, hd]
        cdroms:
          - source: /nowhere/install.iso
            install_only: true
"""
_BLOCK = "  libvirt:\n    use_sudo: false\n"
NO_TASKS = LIBVIRT.replace(
    "tasks:\n  hello:\n    description: say hello\n    command: echo hello\n", "")
VIRTUALBOX = LIBVIRT.replace("  libvirt:\n", "  virtualbox:\n")
#: a provider nothing registers
WARPDRIVE = LIBVIRT.replace("  libvirt:\n", "  warpdrive:\n")
#: a project whose provider block says which runtime it is under
OWN_RUNTIME = LIBVIRT.replace(
    _BLOCK, _BLOCK + "    runtime: local\n    runtime_container: mine\n")
TWO_PROVIDERS = LIBVIRT.replace(
    _BLOCK, _BLOCK + "  virtualbox:\n    headless: true\n")
#: a cluster of a provider the project's ``provider:`` does not name
A_CLUSTERS_OWN_PROVIDER = LIBVIRT.replace(
    "  c1:\n", "  c1:\n    provider: virtualbox\n")
NO_PROVIDER_SECTION = LIBVIRT.replace("provider:\n" + _BLOCK, "")
#: a project config that does not name its project
NO_PROJECT_NAME = LIBVIRT.replace("project: pairs\n", "")
#: ``libvirt:`` with nothing under it
AN_EMPTY_BLOCK = LIBVIRT.replace(_BLOCK, "  libvirt:\n")
#: ``provider:`` with nothing under it
AN_EMPTY_PROVIDER_SECTION = LIBVIRT.replace("provider:\n" + _BLOCK, "provider:\n")

#: the app config at ``~/.config/boxman/boxman.yml``, not one named on the
#: command line
DEFAULT_PATH = object()
#: what load_config() names in the environment, and leaves there
CONF_ENVIRONMENT = ("BOXMAN_CONF_FILE", "BOXMAN_CONF_DIR")

VIRTUALBOX_REFUSED = (
    "the 'virtualbox' provider only supports the 'local' runtime, but the "
    "resolved runtime is 'docker'. Remove the --runtime flag / the "
    "'runtime:' setting in boxman.yml, or set it to 'local'.")
UNKNOWN_PROVIDER = (
    "unknown provider type: 'warpdrive' (supported: docker-compose, libvirt, "
    "virtualbox)")
UNKNOWN_RUNTIME = (
    "unknown runtime 'podman', supported: local, docker, docker-compose")
NO_TASKS_SECTION = ("no 'tasks' section found in conf.yml. Define tasks or "
                    "use --cmd for ad-hoc commands.")
#: the keys every merged provider block ends with
SUDO_LISTS = {"sudo_skip_commands": [], "force_sudo_commands": []}
#: The shapes whose handler main() returns from. After any other handler
#: main() raises SystemExit(0): the same status to a shell, and not the same
#: thing to a caller that runs main() in-process.
RETURNS_TO_ITS_CALLER = ("sessions", "destroy", "import-image")


@pytest.fixture(autouse=True)
def _a_home_of_its_own(tmp_path, monkeypatch):
    """``~`` is this test's: the app config, the cache and whatever else
    boxman keeps there are never the user's."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # the suite's fixture points the cache elsewhere; here it is where boxman
    # puts it, under the HOME above
    monkeypatch.setattr("boxman.config_cache.DEFAULT_CACHE_DIR",
                        "~/.config/boxman/cache")
    # whatever an earlier test's project left in the environment is put
    # back when this test is over
    for name in CONF_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# One run of the CLI, up to the handler
# ---------------------------------------------------------------------------

class _Logged(logging.Handler):
    """What boxman logs, as far as its own level lets through."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelno, record.getMessage()))


class Run:
    """
    One run of ``main()`` on a project in *tmp_path*, with every step on the
    way to the handler recorded in :attr:`steps` as it is entered.

    What it replaces to record them is put back when the run is over, so a
    test may make several.

    Args:
        argv: The sub-command and its arguments.
        handler: The manager method it dispatches to, replaced by a recorder.
        conf: The text of ``conf.yml``; None for no file.
        app_config: The text of the app config, written where
            ``--boxman-conf`` then points; None to point it at a file that
            is not there; :data:`DEFAULT_PATH` to give no ``--boxman-conf``.
        flags: Global flags, put before the sub-command.
        other_runtimes_workdir: Leave a workdir last used by this runtime.
        session_refuses: The session's own config check fails.
        session_checks_itself: Whether the session has anything of its own
            to check; without, its check is the config surface's, which
            checks nothing.
        not_ready: The docker runtime cannot be started.
        manifest_provider: The provider an image's manifest names.
        manifest_error: The manifest cannot be read, for this reason.
    """

    def __init__(self, tmp_path: Path, argv: list[str], handler: str, *,
                 conf: str | None = LIBVIRT,
                 app_config: object = "runtime: local\n",
                 flags: tuple[str, ...] = (),
                 other_runtimes_workdir: str | None = None,
                 session_refuses: bool = False,
                 session_checks_itself: bool = True,
                 not_ready: bool = False,
                 manifest_provider: str = "libvirt",
                 manifest_error: str | None = None) -> None:
        self.home = Path(os.environ["HOME"])
        box = tmp_path / "box"
        box.mkdir(parents=True)
        self.workspace = tmp_path / "ws"
        self.conf = box / "conf.yml"
        self.rendered = box / "conf.rendered.yml"
        if conf is not None:
            self.conf.write_text(conf.replace("{ws}", str(self.workspace)))
        self.default_app_config = self.home / ".config" / "boxman" / "boxman.yml"
        self.app_config = tmp_path / "boxman.yml"
        app_flags = ["--boxman-conf", str(self.app_config)]
        if app_config is DEFAULT_PATH:
            self.app_config, app_flags = self.default_app_config, []
        elif app_config is not None:
            self.app_config.write_text(app_config)
        if other_runtimes_workdir:
            (self.workspace / "c1").mkdir(parents=True)
            (self.workspace / "c1" / "disk.qcow2").write_text("a disk")
            for workdir in (self.workspace, self.workspace / "c1"):
                (workdir / ".boxman-runtime").write_text(
                    other_runtimes_workdir + "\n")
        self._how = types.SimpleNamespace(
            session_refuses=session_refuses,
            session_checks_itself=session_checks_itself, not_ready=not_ready,
            manifest_provider=manifest_provider, manifest_error=manifest_error)

        #: every step entered, in order
        self.steps: list[str] = []
        #: what the handler found when it ran, or None when it did not
        self.at_handler: types.SimpleNamespace | None = None
        #: the provider block each session was built with
        self.built: list[tuple[str, dict]] = []
        #: the whole config each session was built with
        self.session_configs: list[dict] = []
        #: whether each session had been given its manager when it was asked
        #: to check its config
        self.session_had_context: list[bool] = []
        self.prompts: list[str] = []
        #: the exit status: 0 whether main() returned or exited 0
        self.status: int | None = None
        #: whether main() returned (True) or ended in SystemExit (False)
        self.returned = False
        #: the exception that escaped main(), for a run that ended in a
        #: traceback
        self.raised: BaseException | None = None

        logged = _Logged()
        logger = logging.getLogger("boxman")
        level = logger.level
        with pytest.MonkeyPatch.context() as patch:
            self._patch = patch
            patch.chdir(box)
            self._spies(handler)
            patch.setattr(sys, "argv", [
                "boxman", "--conf", str(self.conf), *app_flags, *flags, *argv])
            logger.addHandler(logged)
            try:
                app.main()
                self.status, self.returned = 0, True
            except SystemExit as exc:
                self.status = exc.code
            except Exception as exc:
                self.raised = exc
            finally:
                #: the logger's level when the command ended
                self.level_after = logger.level
                logger.removeHandler(logged)
                logger.setLevel(level)
                for name in CONF_ENVIRONMENT:
                    os.environ.pop(name, None)
        self.errors = [text for levelno, text in logged.records
                       if levelno >= logging.ERROR]
        self.warnings = [text for levelno, text in logged.records
                         if levelno == logging.WARNING]
        #: how main() ended, as its caller sees it: "returned", "exit <code>"
        #: for a SystemExit, or "raised <exception>" for a traceback
        self.ending = (
            "returned" if self.returned
            else f"raised {type(self.raised).__name__}" if self.raised is not None
            else f"exit {self.status}")

    # -- the recorders ----------------------------------------------------

    def _spy(self, owner, name, label, instead=None) -> None:
        """Record *label* when *owner*.*name* is entered, then run it, or
        *instead* in its place."""
        original = inspect.getattr_static(owner, name)
        static = isinstance(original, staticmethod)
        call = (original.__func__
                if isinstance(original, (staticmethod, classmethod))
                else original)

        def entered(*args, **kwargs):
            self.steps.append(label(*args, **kwargs) if callable(label) else label)
            if instead is not None:
                return instead(*args, **kwargs)
            return call(*args, **kwargs)
        self._patch.setattr(
            owner, name, staticmethod(entered) if static else entered)

    def _recorded(self, label: str, check):
        """*check*, recording *label* when it is entered."""
        def entered(*args, **kwargs):
            self.steps.append(label)
            return check(*args, **kwargs)
        return entered

    def _spies(self, handler: str) -> None:
        spy, how = self._spy, self._how
        # building the manager
        spy(BoxmanManager, "__init__",
            lambda manager, config=None:
            "manager()" if config is None else "manager(conf)")
        spy(BoxmanManager, "load_config", "render conf")
        spy(BoxmanManager, "resolve_workspace_defaults", "workspace defaults")
        # the projects cache's handler, which makes nothing
        spy(BoxmanCache, "__init__", "cache")

        # the app config: read, and the default written when nothing is
        # where it belongs, once the checks the config decides are passed
        spy(app, "read_boxman_config", "read app config")
        spy(app, "make_default_boxman_config", "app config created")
        spy(BoxmanManager, "load_app_config", "load_app_config")

        # the runtime
        runtime = BoxmanManager.__dict__["runtime"]

        def name_runtime(manager, value):
            self.steps.append(f"runtime = {value}")
            runtime.fset(manager, value)
        self._patch.setattr(
            BoxmanManager, "runtime", property(runtime.fget, name_runtime))
        spy(manager_module, "create_runtime",
            lambda name, **kwargs: f"create runtime {name}")
        spy(BoxmanManager, "reconcile_workdirs_with_runtime", "reconcile workdirs")

        def bound(runtime, conf, config, allow_recreate=None):
            return ("bind project" if allow_recreate is None
                    else f"bind project (allow_recreate={allow_recreate})")
        spy(RuntimeBase, "bind_project", bound)
        spy(DockerComposeRuntime, "bind_project", bound)
        spy(BoxmanManager, "collect_workdirs", "collect workdirs")
        spy(BoxmanManager, "prepare_runtime_workdirs", "prepare workdirs",
            instead=lambda manager, workdirs: None)
        spy(RuntimeBase, "ensure_ready", "ensure_ready")

        def start(runtime):
            if how.not_ready:
                raise RuntimeUnavailable("docker is not available")
        spy(DockerComposeRuntime, "ensure_ready", "ensure_ready", instead=start)

        # the sessions
        def manifest(*args, **kwargs):
            if how.manifest_error:
                raise ValueError(how.manifest_error)
            return {"provider": how.manifest_provider}, "/nowhere/manifest.json"
        spy(ImageImporter, "load_manifest_from_uri", "load manifest",
            instead=manifest)
        spy(app, "ensure_provider_runs_under",
            lambda provider, runtime: f"guard {provider}")
        spy(BoxmanManager, "get_provider_config_with_runtime", "provider config")
        create_session = app.create_session

        def build(provider, config):
            if provider not in PROVIDERS:
                # the registry's own refusal
                return create_session(provider, config)
            self.built.append((provider, dict(config["provider"][provider])))
            self.session_configs.append(config)
            if not how.session_checks_itself:
                # the config surface alone: its check checks nothing
                return SessionConfigMixin()
            session = session_double(provider, config["provider"][provider])

            def check():
                self.steps.append("validate session")
                self.session_had_context.append(
                    isinstance(session.project_context, ProjectContext))
                if how.session_refuses:
                    raise ConfigError("guest_clock_wait must be a number")
            session.validate_provider_config.side_effect = check
            return session
        spy(app, "create_session",
            lambda provider, config: f"create session {provider}", instead=build)
        spy(BoxmanManager, "register_session",
            lambda manager, provider, session: f"register session {provider}")

        # the handler's own checks of the config and the arguments, made
        # where they are recorded
        for name, row in app.VERBS.items():
            if row.precheck is not None:
                self._patch.setitem(app.VERBS, name, dataclasses.replace(
                    row, precheck=self._recorded("precheck", row.precheck)))

        # the verb
        def verb(manager, *args, **kwargs):
            self.at_handler = types.SimpleNamespace(
                args=args, kwargs=kwargs, manager=manager,
                runtime=manager.runtime,
                runtime_made=manager._runtime_instance is not None,
                config=manager.config, app_config=manager.app_config,
                sessions=dict(manager._get_sessions()),
                level=logging.getLogger("boxman").level)
        spy(BoxmanManager, handler,
            lambda manager, *args, **kwargs:
            "handler" + (f"({', '.join(sorted(kwargs))})" if kwargs else ""),
            instead=verb)

        def ask(text=""):
            self.steps.append("prompt")
            self.prompts.append(text)
            raise EOFError
        self._patch.setattr("builtins.input", ask)


# ---------------------------------------------------------------------------
# The sub-commands, and the shape of each one's setup
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    """A sub-command as it is typed, and the handler it dispatches to."""
    name: str
    handler: str
    argv: tuple[str, ...]


#: what a handler refuses to go without that the parser does not require
NEEDS = {"snapshot_delete": ("--name", "value")}


def _every_sub_command() -> list[Case]:
    """Each leaf of the parser, with the arguments it requires, and those
    its handler does (:data:`NEEDS`)."""
    argv, sys.argv = sys.argv, ["boxman"]
    try:
        parser = cli_parser.parse_args()
    finally:
        sys.argv = argv
    cases = []

    def walk(sub, path):
        groups = [action for action in sub._actions
                  if isinstance(action, argparse._SubParsersAction)]
        if not groups:
            required = []
            for action in sub._actions:
                if isinstance(action, argparse._HelpAction):
                    continue
                if action.required or (not action.option_strings
                                       and action.nargs not in ("?", "*")):
                    value = ("file:///nowhere/manifest.json"
                             if action.dest == "manifest_uri" else "value")
                    required += ([action.option_strings[0], value]
                                 if action.option_strings else [value])
            handler = sub._defaults["handler"]
            cases.append(Case(" ".join(path), handler,
                              (*path, *required, *NEEDS.get(handler, ()))))
            return
        seen = set()
        for action in groups:
            for name, child in action._name_parser_map.items():
                if id(child) not in seen:
                    seen.add(id(child))
                    walk(child, [*path, name])
    walk(parser, [])
    return cases


CASES = _every_sub_command() + [
    # the same handlers, by the flags that change what they are given
    Case("up --force", "up", ("up", "--force")),
    Case("provision --force", "provision", ("provision", "--force")),
    # the same --force, on verbs that do not ask to destroy a guest
    Case("create-templates --force", "create_templates",
         ("create-templates", "--force")),
    Case("snapshot take --overwrite", "snapshot_take",
         ("snapshot", "take", "--name", "s1", "--overwrite")),
    Case("import-image --provider", "import_image",
         ("import-image", "--uri", "file:///nowhere/manifest.json",
          "--provider", "libvirt")),
    Case("ps --json", "ps", ("ps", "--json")),
]

#: the handlers given a session for each provider, with the runtime started
SESSIONS = (
    "provision", "up", "update", "down", "deprovision",
    "snapshot_take", "snapshot_list", "snapshot_log", "snapshot_restore",
    "snapshot_delete", "snapshot_collapse", "snapshot_prune",
    "storage_df", "storage_trim", "storage_compact", "storage_optimize",
    "storage_compress_snapshots",
    "suspend_vm", "resume_vm", "save_vm", "finish_install", "start_vm",
    "pxe_boot",
    "netlab_deploy", "netlab_destroy", "netlab_inspect",
)

#: handler -> the shape of its setup (see :func:`steps_of`)
SHAPE = {
    "list_projects": "nothing",
    "push_image": "nothing",
    "inspect_image": "nothing",
    "run_task": "project",
    "ssh_session": "project",
    "exec_container": "project",
    # it prints a command the lab and its arguments decide
    "netlab_ssh": "project",
    "show_conf": "conf",
    "ps": "viewer",
    "storage_pools": "viewer",
    "destroy_runtime": "destroy-runtime",
    "create_templates": "create-templates",
    "destroy": "destroy",
    "import_image": "import-image",
    **dict.fromkeys(SESSIONS, "sessions"),
}

#: shapes that need no conf.yml
WITHOUT_A_PROJECT = ("nothing", "import-image")


def names_no_project(run) -> str:
    """What every verb that loads the project config says of one that does
    not name its project."""
    return f"{run.conf} names no project: add a line 'project: <name>'"

PROJECT = ["manager(conf)", "render conf", "workspace defaults", "cache"]
NO_PROJECT = ["manager()", "cache"]


def guards_of(*providers: str) -> list[str]:
    """The steps that ask whether each of *providers* runs under the
    runtime: all of them, before the runtime is given the workdirs or
    started."""
    return [f"guard {provider}" for provider in providers]


def sessions_of(*providers: str) -> list[str]:
    """The steps that build one session for each of *providers*."""
    return [step for provider in providers for step in (
        "provider config", f"create session {provider}",
        "validate session", f"register session {provider}")]


def steps_of(case: Case, runtime: str = "local", provider: str = "libvirt",
             created: bool = False) -> list[str]:
    """
    The steps *case* is given when nothing fails, under *runtime* as the
    user spelled it.

    *created* is for a run that finds no app config where the default one
    belongs.
    """
    shape = SHAPE[case.handler]
    docker = runtime != "local"
    # the handler's own checks, once every other check is made
    pre = ["precheck"] if app.VERBS[case.handler].precheck is not None else []
    if shape == "nothing":
        return [*NO_PROJECT, "handler"]
    if shape == "project":
        return [*PROJECT, *pre, "handler"]
    app_config = ["read app config", "load_app_config", f"runtime = {runtime}"]
    # written once the steps that refuse what the config decides are passed
    made = ["app config created"] if created else []
    make = f"create runtime {runtime}"
    if shape == "conf":
        # the runtime is made by asking it for the provider config, and is
        # never bound to the project
        return [*PROJECT, *app_config, "provider config", make, *made,
                "handler(merged_provider)"]
    if shape == "viewer":
        return [*PROJECT, *app_config, make, "bind project", *made, "handler"]

    # the working path: bound for work, its workdirs brought to where
    # commands run
    recreate = case.handler in ("provision", "up") and "--force" in case.argv
    bind = f"bind project (allow_recreate={recreate})"
    mounts = ["collect workdirs", "prepare workdirs"] if docker else []
    guards, sessions = guards_of(provider), sessions_of(provider)
    if shape == "destroy-runtime":
        return [*PROJECT, *app_config, make, "reconcile workdirs", bind,
                *made, *mounts, "handler"]
    if shape == "create-templates":
        return [*PROJECT, *app_config, make, "reconcile workdirs", bind,
                *made, *mounts, "ensure_ready", "handler"]
    if shape == "sessions":
        return [*PROJECT, *app_config, make, "reconcile workdirs", bind,
                *guards, *sessions, *pre, *made, *mounts, "ensure_ready",
                "handler"]
    if shape == "destroy":
        # no question about the workdir it is about to remove, and the
        # runtime is its own to start
        return [*PROJECT, *app_config, make, bind, *guards, *sessions, *pre,
                *made, *mounts, "handler"]
    assert shape == "import-image", shape
    # no project: nothing to mount, and the provider is the manifest's (or
    # the one named on the command line, which saves the look)
    manifest = [] if "--provider" in case.argv else ["load manifest"]
    return [*NO_PROJECT, *app_config, make, "reconcile workdirs", bind,
            *manifest, *guards_of("libvirt"), *sessions_of("libvirt"), *made,
            *(["collect workdirs"] if docker else []), "ensure_ready", "handler"]


def until(steps: list[str], step: str) -> list[str] | None:
    """*steps* up to the first one that starts with *step*, which is where
    the run stops; None when the shape has no such step."""
    for index, entered in enumerate(steps):
        if entered.startswith(step):
            return steps[:index + 1]
    return None


# ---------------------------------------------------------------------------
# The scenarios
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    """How a run ends: its steps, its exit status (None for a traceback),
    what it logs at ERROR, and the exception a traceback is of."""
    steps: list[str]
    status: int | None = 0
    errors: list[str] = field(default_factory=list)
    raised: type | None = None

    def ending(self, case: Case) -> str:
        """How main() ends for its caller, as :attr:`Run.ending` has it. A
        command that fails exits with its status; one that succeeds returns
        or exits 0, by the shape of its setup."""
        if self.raised is not None:
            return f"raised {self.raised.__name__}"
        if self.status == 0 and SHAPE[case.handler] in RETURNS_TO_ITS_CALLER:
            return "returned"
        return f"exit {self.status}"


def _ok(case, run, runtime="local", **how):
    return Outcome(steps_of(case, runtime, **how))


def all_goes_well(case, run):
    return _ok(case, run)


def under_the_docker_runtime(case, run):
    return _ok(case, run, "docker")


def no_conf(case, run):
    if case.handler == "storage_pools":
        # libvirt's pools can be asked for without a project: on this host
        return Outcome([*NO_PROJECT, "read app config", "load_app_config",
                        "runtime = local", "handler"])
    if SHAPE[case.handler] in WITHOUT_A_PROJECT:
        return _ok(case, run)
    return Outcome(["manager(conf)", "render conf"], 2,
                   [f"project config not found: {run.conf}"])


def no_conf_under_the_docker_runtime(case, run):
    if case.handler == "storage_pools":
        # before boxman.yml is read, or made: only --runtime decides it
        return Outcome(NO_PROJECT, 2, [
            f"no project config found ({run.conf}): under the 'docker' "
            f"runtime libvirt runs in a project's container, so run this "
            f"beside that project's conf.yml"])
    if SHAPE[case.handler] in WITHOUT_A_PROJECT:
        return _ok(case, run, "docker")
    return Outcome(["manager(conf)", "render conf"], 2,
                   [f"project config not found: {run.conf}"])


def an_empty_conf(case, run):
    # the empty mapping, as the load takes it (ODDITY 4, a traceback, fixed)
    return a_conf_that_is_an_empty_mapping(case, run)


def a_conf_that_is_an_empty_mapping(case, run):
    # it names no project (ODDITIES 2 and 5, fixed)
    return a_conf_that_names_no_project(case, run)


def a_conf_that_names_no_project(case, run):
    if SHAPE[case.handler] in WITHOUT_A_PROJECT:
        return _ok(case, run)
    # refused once it is loaded, before boxman.yml is looked at; `storage
    # pools` too, which loads the conf.yml beside it
    return Outcome(PROJECT, 2, [names_no_project(run)])


def an_invalid_conf(case, run):
    if SHAPE[case.handler] in WITHOUT_A_PROJECT:
        return _ok(case, run)
    return Outcome(["manager(conf)", "render conf"], 2, [
        f"invalid YAML in {run.conf}: expected ',' or ']', but got "
        f"'<stream end>' at line 1, column 19 (positions refer to the "
        f"rendered copy: {run.rendered})"])


def a_conf_without_tasks(case, run):
    if case.handler == "run_task":
        return Outcome([*PROJECT, "precheck"], 2, [NO_TASKS_SECTION])
    return _ok(case, run)


def no_app_config_at_the_path_given(case, run):
    stopped = until(steps_of(case), "read app config")
    if stopped is None:
        return _ok(case, run)
    # ODDITY 3, a traceback, fixed
    return Outcome(stopped, 2, [f"boxman config not found: {run.app_config}"])


def no_app_config_at_the_default_path(case, run):
    return _ok(case, run, created=True)


def an_invalid_app_config(case, run):
    stopped = until(steps_of(case), "read app config")
    if stopped is None:
        return _ok(case, run)
    return Outcome(stopped, 2, [
        f"invalid YAML in {run.app_config}: expected ',' or ']', but got "
        f"'<stream end>' at line 1, column 19"])


def an_unknown_runtime(case, run):
    stopped = until(steps_of(case, "podman"), "create runtime")
    if stopped is None:
        return _ok(case, run, "podman")
    return Outcome(stopped, 2, [UNKNOWN_RUNTIME])


def a_provider_that_is_refused(case, run):
    stopped = until(steps_of(case, "docker", "virtualbox"), "guard virtualbox")
    if stopped is None:
        return _ok(case, run, "docker", provider="virtualbox")
    # `snapshot log` is told too (ODDITY 1, fixed)
    return Outcome(stopped, 2, [VIRTUALBOX_REFUSED])


def a_provider_nothing_registers(case, run):
    stopped = until(steps_of(case, provider="warpdrive"),
                    "create session warpdrive")
    if stopped is None:
        return _ok(case, run, provider="warpdrive")
    # `snapshot log` is told too (ODDITY 1, fixed)
    return Outcome(stopped, 2, [UNKNOWN_PROVIDER])


def a_session_that_refuses_its_config(case, run):
    stopped = until(steps_of(case), "validate session")
    if stopped is None:
        return _ok(case, run)
    return Outcome(stopped, 2, ["guest_clock_wait must be a number"])


def a_runtime_that_cannot_be_started(case, run):
    stopped = until(steps_of(case, "docker"), "ensure_ready")
    if stopped is None:
        return _ok(case, run, "docker")
    return Outcome(stopped, 2, ["docker is not available"])


def a_workdir_last_used_by_another_runtime(case, run):
    steps = steps_of(case, "docker")
    if "reconcile workdirs" in steps and SHAPE[case.handler] != "import-image":
        # one question for the workspace and one for the cluster's workdir
        at = steps.index("reconcile workdirs") + 1
        steps[at:at] = ["prompt", "prompt"]
    return Outcome(steps)


#: scenario -> how the run is set up, and how each case ends in it
SCENARIOS = {
    "all goes well": ({}, all_goes_well),
    "under the docker runtime": (
        {"flags": ("--runtime", "docker")}, under_the_docker_runtime),
    "no conf.yml": ({"conf": None}, no_conf),
    "no conf.yml, under the docker runtime": (
        {"conf": None, "flags": ("--runtime", "docker")},
        no_conf_under_the_docker_runtime),
    "an empty conf.yml": ({"conf": ""}, an_empty_conf),
    "a conf.yml that is an empty mapping": (
        {"conf": "{}\n"}, a_conf_that_is_an_empty_mapping),
    "a conf.yml that names no project": (
        {"conf": NO_PROJECT_NAME}, a_conf_that_names_no_project),
    "an invalid conf.yml": ({"conf": "project: [unclosed\n"}, an_invalid_conf),
    "a conf.yml without tasks": ({"conf": NO_TASKS}, a_conf_without_tasks),
    "no app config at the path given": (
        {"app_config": None}, no_app_config_at_the_path_given),
    "no app config at the default path": (
        {"app_config": DEFAULT_PATH}, no_app_config_at_the_default_path),
    "an invalid app config": (
        {"app_config": "runtime: [unclosed\n"}, an_invalid_app_config),
    "an unknown runtime": (
        {"app_config": "runtime: podman\n"}, an_unknown_runtime),
    "a provider that is refused": (
        {"conf": VIRTUALBOX, "flags": ("--runtime", "docker")},
        a_provider_that_is_refused),
    "a provider nothing registers": (
        {"conf": WARPDRIVE}, a_provider_nothing_registers),
    "a session that refuses its config": (
        {"session_refuses": True}, a_session_that_refuses_its_config),
    "a runtime that cannot be started": (
        {"flags": ("--runtime", "docker"), "not_ready": True},
        a_runtime_that_cannot_be_started),
    "a workdir last used by another runtime": (
        {"flags": ("--runtime", "docker"), "other_runtimes_workdir": "local"},
        a_workdir_last_used_by_another_runtime),
}


def _ids(names):
    return [name.replace(" ", "-") for name in names]


def every_case(*shapes: str, but: bool = False):
    """Parametrise over the cases of *shapes*; of every other shape with
    *but*; of all of them with none."""
    cases = [case for case in CASES
             if not shapes or (SHAPE[case.handler] in shapes) is not but]
    return pytest.mark.parametrize(
        "case", cases, ids=_ids(case.name for case in cases))


every_scenario = pytest.mark.parametrize(
    "scenario", list(SCENARIOS), ids=_ids(SCENARIOS))


class TestEverySubCommandInEveryScenario:

    def test_every_handler_has_a_shape(self):
        assert {case.handler for case in CASES} == set(SHAPE)
        assert set(SHAPE) == set(app._CLI_HANDLERS)

    @every_scenario
    @every_case()
    def test_the_steps_the_ending_and_what_is_said(
            self, tmp_path, case, scenario):
        setup, ending = SCENARIOS[scenario]
        run = Run(tmp_path, list(case.argv), case.handler, **setup)
        expected = ending(case, run)

        assert run.steps == expected.steps
        assert run.status == expected.status
        assert run.ending == expected.ending(case)
        assert run.errors == expected.errors
        if expected.raised is None:
            assert run.raised is None
        else:
            assert type(run.raised) is expected.raised
        # the handler runs once, last, when nothing stopped the run
        reached = [step for step in run.steps if step.startswith("handler")]
        assert len(reached) == (1 if expected.steps[-1].startswith("handler")
                                else 0)
        assert (run.at_handler is not None) is bool(reached)

    @every_scenario
    @every_case()
    def test_what_is_left_on_disk(self, tmp_path, case, scenario):
        """Each file appears at a step of its own: the rendered copy when the
        conf is rendered, the default app config when it is asked for and is
        not there. The cache directory is made by no step: only when the
        projects cache is written, which the setup never does."""
        setup, _ending = SCENARIOS[scenario]
        run = Run(tmp_path, list(case.argv), case.handler, **setup)
        cache = run.home / ".config" / "boxman" / "cache"

        assert not cache.exists()
        assert run.rendered.is_file() is (
            "render conf" in run.steps and run.conf.is_file())
        assert run.default_app_config.is_file() is (
            "app config created" in run.steps)
        if "other_runtimes_workdir" not in setup:
            # the handler was not run, and nothing before it makes a workdir
            assert not run.workspace.exists()


# ---------------------------------------------------------------------------
# The differences between sub-commands
# ---------------------------------------------------------------------------

def _case(name: str) -> Case:
    return next(case for case in CASES if case.name == name)


def _run(tmp_path, name: str, *more: str, **setup) -> Run:
    """Run the sub-command *name*, with *more* arguments after its own."""
    case = _case(name)
    return Run(tmp_path, [*case.argv, *more], case.handler, **setup)


class TestBeforeAnySubCommand:

    @pytest.mark.parametrize("argv", [["--version"], ["--version", "up"]],
                             ids=["alone", "with-a-sub-command"])
    def test_version_prints_it_and_sets_nothing_up(
            self, tmp_path, capsys, argv):
        run = Run(tmp_path, argv, "up")
        assert (run.status, run.returned, run.steps) == (0, False, [])
        assert capsys.readouterr().out == f"v{boxman.metadata.version}\n"

    def test_no_sub_command_prints_the_help_and_exits_1(self, tmp_path, capsys):
        run = Run(tmp_path, [], "up")
        assert (run.status, run.steps) == (1, [])
        assert capsys.readouterr().out.startswith("usage: ")

    def test_arguments_no_sub_command_takes_are_refused_with_exit_2(
            self, tmp_path, capsys):
        run = _run(tmp_path, "up", "--no-such-flag")
        assert (run.status, run.steps) == (2, [])
        assert "unrecognized arguments: --no-such-flag" in capsys.readouterr().err

    def test_run_takes_them_for_its_task(self, tmp_path):
        run = _run(tmp_path, "run", "--no-such-flag")
        assert run.status == 0
        (parsed,) = run.at_handler.args
        assert parsed.remaining_args == ["--no-such-flag"]

    @pytest.mark.parametrize("name", ["no_such_verb", "load_config", "__init__"])
    def test_a_handler_that_is_not_a_verb_is_refused_with_exit_2(
            self, tmp_path, monkeypatch, capsys, name):
        """Dispatch is by name: a name the parser sets is looked up on the
        manager only when it is one of the verbs, whatever else the manager
        has by that name."""
        parser = cli_parser.parse_args()
        (subparsers,) = [action for action in parser._actions
                         if isinstance(action, argparse._SubParsersAction)]
        subparsers.choices["list"].set_defaults(handler=name)
        monkeypatch.setattr(app, "parse_args", lambda: parser)

        run = Run(tmp_path, ["list"], "list_projects")
        assert (run.status, run.steps) == (2, [])
        assert f"unknown command handler: {name}" in capsys.readouterr().err


class TestHowASuccessfulVerbEnds:
    """A shell sees status 0 either way. A caller that runs main()
    in-process sees which: it gets main() back, or a SystemExit to catch."""

    @every_case(*RETURNS_TO_ITS_CALLER)
    def test_a_verb_given_sessions_returns_and_does_not_exit(
            self, tmp_path, case):
        """main() comes back: a caller that runs one of these in-process is
        not thrown a SystemExit."""
        run = Run(tmp_path, list(case.argv), case.handler)
        assert run.ending == "returned"
        assert (run.status, run.returned) == (0, True)

    @every_case(*RETURNS_TO_ITS_CALLER, but=True)
    def test_every_other_verb_exits_0_once_its_handler_has_run(
            self, tmp_path, case):
        """main() does not come back: it raises SystemExit(0), with the
        code 0 and not None."""
        run = Run(tmp_path, list(case.argv), case.handler)
        assert run.ending == "exit 0"
        assert (run.status, run.returned) == (0, False)
        assert run.steps[-1].startswith("handler")

    @every_case()
    def test_every_verb_ends_with_status_0(self, tmp_path, case):
        """Whether main() returns or exits 0 is the same to a shell."""
        run = Run(tmp_path, list(case.argv), case.handler)
        assert run.status == 0
        assert run.raised is None

    def test_ps_json_exits_0_with_the_log_put_back(self, tmp_path):
        run = _run(tmp_path, "ps --json")
        assert run.ending == "exit 0"
        assert run.level_after < logging.CRITICAL

    def test_snapshot_log_returns_with_the_log_still_silenced(self, tmp_path):
        run = _run(tmp_path, "snapshot log")
        assert run.ending == "returned"
        assert run.level_after == logging.CRITICAL + 1

    @every_case()
    def test_the_handler_is_handed_the_parsed_arguments_and_nothing_else(
            self, tmp_path, case):
        run = Run(tmp_path, list(case.argv), case.handler)
        (parsed,) = run.at_handler.args
        assert parsed.handler == case.handler
        assert set(run.at_handler.kwargs) == (
            {"merged_provider"} if case.handler == "show_conf" else set())

    @every_case()
    def test_the_handler_finds_a_session_for_each_provider_or_none(
            self, tmp_path, case):
        run = Run(tmp_path, list(case.argv), case.handler)
        expected = (["libvirt"] if SHAPE[case.handler] in (
            "sessions", "destroy", "import-image") else [])
        assert list(run.at_handler.sessions) == expected
        assert [provider for provider, _block in run.built] == expected


class TestTheWorkdirQuestion:
    """A workdir last used by another runtime is asked about before work is
    done in it."""

    @every_case("sessions", "create-templates", "destroy-runtime")
    def test_a_working_verb_asks_once_for_each_workdir(self, tmp_path, case):
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"), other_runtimes_workdir="local")
        assert run.prompts == [
            f"Use a runtime-specific path '{workdir}-docker-runtime' for "
            f"this run? [y/N]: "
            for workdir in (run.workspace, run.workspace / "c1")]
        # no answer is taken for a no, and the verb goes on; `snapshot log`
        # has silenced the log by then, so it asks and then says nothing
        assert run.warnings == ([] if case.handler == "snapshot_log" else [
            f"continuing with '{workdir}' despite runtime mismatch "
            f"(previous: 'local', current: 'docker-compose')"
            for workdir in (run.workspace, run.workspace / "c1")])
        assert run.status == 0

    @every_case("sessions", "create-templates", "destroy-runtime", but=True)
    def test_a_viewer_destroy_and_a_verb_with_no_project_do_not_ask(
            self, tmp_path, case):
        """`destroy` is about to remove the workdir: asking would be absurd."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"), other_runtimes_workdir="local")
        assert run.prompts == []
        assert run.status == 0

    @every_case("sessions", "create-templates", "destroy-runtime")
    def test_it_is_asked_before_the_runtime_is_bound_to_the_project(
            self, tmp_path, case):
        """The answer decides which workdirs the runtime is given."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"), other_runtimes_workdir="local")
        asked = max(index for index, step in enumerate(run.steps)
                    if step == "prompt")
        (bound,) = [index for index, step in enumerate(run.steps)
                    if step.startswith("bind project")]
        assert asked < bound < run.steps.index("collect workdirs")


class TestWhichVerbsStartTheRuntime:

    @every_case()
    def test_only_the_verbs_that_work_in_it(self, tmp_path, case):
        """Not a viewer, not `destroy-runtime`, and not `destroy`, which
        starts it as far as it can by itself."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"))
        started = SHAPE[case.handler] in (
            "sessions", "create-templates", "import-image")
        assert run.steps.count("ensure_ready") == (1 if started else 0)

    @every_case("sessions", "create-templates", "import-image")
    def test_it_is_started_after_its_workdirs_are_brought_to_it(
            self, tmp_path, case):
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"))
        assert (run.steps.index("collect workdirs")
                < run.steps.index("ensure_ready"))


class TestWhatTheRuntimeIsBoundWith:

    @every_case()
    def test_a_viewer_leaves_recreating_as_configured_a_working_verb_says(
            self, tmp_path, case):
        """Only `provision --force` and `up --force` may recreate the
        runtime's container under running guests."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"))
        binds = [step for step in run.steps if step.startswith("bind project")]
        shape = SHAPE[case.handler]
        if shape in ("nothing", "project", "conf"):
            assert binds == []
        elif shape == "viewer":
            assert binds == ["bind project"]
        elif case.name in ("up --force", "provision --force"):
            assert binds == ["bind project (allow_recreate=True)"]
        else:
            assert binds == ["bind project (allow_recreate=False)"]

    @every_case()
    def test_workdirs_are_brought_to_the_runtime_for_working_verbs_only(
            self, tmp_path, case):
        """`destroy` and `destroy-runtime` included; `import-image` has no
        project, so it looks and finds none to bring."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  flags=("--runtime", "docker"))
        shape = SHAPE[case.handler]
        working = shape in ("sessions", "create-templates", "destroy-runtime",
                            "destroy")
        assert run.steps.count("collect workdirs") == (
            1 if working or shape == "import-image" else 0)
        assert run.steps.count("prepare workdirs") == (1 if working else 0)

    @every_case()
    def test_nothing_is_brought_to_a_runtime_that_shares_this_hosts_files(
            self, tmp_path, case):
        run = Run(tmp_path, list(case.argv), case.handler)
        assert "collect workdirs" not in run.steps
        assert "prepare workdirs" not in run.steps


class TestVerboseCommands:

    @every_case()
    def test_vvv_reaches_the_providers_of_a_working_verb_only(
            self, tmp_path, case):
        """-vvv makes the providers echo their commands. `ps`, `conf` and
        `storage pools` are not given that."""
        run = Run(tmp_path, list(case.argv), case.handler,
                  app_config="runtime: local\nproviders:\n  libvirt:\n"
                             "    uri: qemu:///system\n",
                  flags=("-vvv",))
        shape = SHAPE[case.handler]
        if shape in ("nothing", "project"):
            assert run.at_handler.app_config is None
            return
        libvirt = run.at_handler.app_config["providers"]["libvirt"]
        assert ("verbose" in libvirt) is (shape not in ("conf", "viewer"))
        if shape not in ("conf", "viewer"):
            assert libvirt["verbose"] is True

    @pytest.mark.parametrize("flag", ["-v", "-vv"])
    def test_v_and_vv_do_not(self, tmp_path, flag):
        run = _run(tmp_path, "up",
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///system\n",
                   flags=(flag,))
        assert "verbose" not in run.at_handler.app_config["providers"]["libvirt"]

    def test_vvv_is_in_the_block_a_session_is_built_with(self, tmp_path):
        run = _run(tmp_path, "up",
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///system\n",
                   flags=("-vvv",))
        (_provider, block), = run.built
        assert block["verbose"] is True

    def test_vvv_with_no_providers_in_the_app_config_adds_an_empty_section(
            self, tmp_path):
        run = _run(tmp_path, "up", flags=("-vvv",))
        assert run.at_handler.app_config == {"runtime": "local", "providers": {}}


class TestViewersThatQuietTheLog:

    def test_snapshot_log_runs_with_the_log_silenced_and_leaves_it_so(
            self, tmp_path):
        run = _run(tmp_path, "snapshot log")
        assert run.at_handler.level == logging.CRITICAL + 1
        assert run.level_after == logging.CRITICAL + 1

    def test_ps_json_runs_with_the_log_silenced_and_puts_it_back(
            self, tmp_path):
        run = _run(tmp_path, "ps --json")
        assert run.at_handler.level == logging.CRITICAL + 1
        assert run.level_after < logging.CRITICAL

    @pytest.mark.parametrize("name", ["ps", "snapshot list", "conf"])
    def test_other_verbs_run_with_the_log_as_it_was(self, tmp_path, name):
        run = _run(tmp_path, name)
        assert run.at_handler.level < logging.WARNING

    @pytest.mark.parametrize("name", ["snapshot log", "ps --json"])
    def test_a_failure_that_is_raised_is_still_said(self, tmp_path, name):
        """As the failures of oddity 1 are, now that they are raised rather
        than logged where they are met."""
        run = _run(tmp_path, name, conf=None)
        assert (run.status, run.errors) == (
            2, [f"project config not found: {run.conf}"])


class TestRunWithoutTasks:

    @pytest.mark.parametrize("more", [("--cmd", "echo hello"), ("--list",)],
                             ids=["an-ad-hoc-command", "listing-the-tasks"])
    def test_is_let_through_when_it_needs_none(self, tmp_path, more):
        case = Case("run", "run_task", ("run", *more))
        run = Run(tmp_path, list(case.argv), case.handler, conf=NO_TASKS)
        assert (run.ending, run.errors) == ("exit 0", [])
        assert run.steps == [*PROJECT, "precheck", "handler"]

    def test_is_refused_after_the_project_name_check(self, tmp_path):
        """An empty mapping has no tasks either; it is the project's name
        that is said to be missing."""
        run = _run(tmp_path, "run", conf="{}\n")
        assert (run.status, run.errors) == (2, [names_no_project(run)])


class TestStoragePoolsWithoutAProject:

    def test_it_asks_this_hosts_libvirt_whatever_boxman_yml_says(
            self, tmp_path):
        """Only the --runtime flag is looked at: with none, the runtime is
        the local one even when boxman.yml names docker, and no runtime is
        made or bound before the handler."""
        run = _run(tmp_path, "storage pools", conf=None,
                   app_config="runtime: docker\n")
        assert run.steps == [*NO_PROJECT, "read app config", "load_app_config",
                             "runtime = local", "handler"]
        assert run.at_handler.runtime == "local"
        assert run.at_handler.runtime_made is False
        assert run.at_handler.config is None

    def test_runtime_local_on_the_command_line_is_the_same(self, tmp_path):
        run = _run(tmp_path, "storage pools", conf=None,
                   flags=("--runtime", "local"))
        assert (run.ending, run.at_handler.runtime) == ("exit 0", "local")

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose"])
    def test_another_runtime_on_the_command_line_is_refused_as_it_was_typed(
            self, tmp_path, runtime):
        run = _run(tmp_path, "storage pools", conf=None,
                   flags=("--runtime", runtime))
        assert (run.status, run.errors) == (2, [
            f"no project config found ({run.conf}): under the '{runtime}' "
            f"runtime libvirt runs in a project's container, so run this "
            f"beside that project's conf.yml"])
        assert run.at_handler is None

    def test_with_a_project_it_follows_boxman_yml(self, tmp_path):
        run = _run(tmp_path, "storage pools", app_config="runtime: docker\n")
        assert run.at_handler.runtime == "docker"
        assert "bind project" in run.steps

    def test_with_a_project_that_is_an_empty_mapping_it_is_refused(self, tmp_path):
        """It went on, as it was not one of the five verbs of oddity 5. It
        loads the conf.yml beside it, which names no project."""
        run = _run(tmp_path, "storage pools", conf="{}\n")
        assert (run.status, run.errors) == (2, [names_no_project(run)])
        assert run.steps == PROJECT


class TestImportImage:

    def test_the_manifest_is_read_before_the_runtime_is_started(self, tmp_path):
        """Its provider is asked whether it runs under the runtime, and a
        manifest that cannot be read is refused, before the runtime is
        started."""
        run = _run(tmp_path, "import-image")
        assert run.steps.index("load manifest") < run.steps.index("guard libvirt")
        assert run.steps.index("guard libvirt") < run.steps.index("ensure_ready")

    def test_where_the_manifest_was_fetched_to_is_handed_on(self, tmp_path):
        """So the session does not fetch it a second time."""
        run = _run(tmp_path, "import-image")
        (parsed,) = run.at_handler.args
        assert parsed.manifest_local_path == "/nowhere/manifest.json"

    def test_a_provider_on_the_command_line_saves_reading_it(self, tmp_path):
        run = _run(tmp_path, "import-image --provider")
        assert "load manifest" not in run.steps
        (parsed,) = run.at_handler.args
        assert not hasattr(parsed, "manifest_local_path")

    def test_the_manifests_provider_is_taken_in_any_case(self, tmp_path):
        run = _run(tmp_path, "import-image", manifest_provider="LibVirt")
        assert run.status == 0
        assert [provider for provider, _block in run.built] == ["libvirt"]
        assert list(run.at_handler.sessions) == ["libvirt"]

    def test_a_manifest_that_cannot_be_read_is_one_line_and_exit_2(
            self, tmp_path):
        run = _run(tmp_path, "import-image",
                   manifest_error="unsupported manifest URI scheme: gopher")
        assert (run.status, run.errors) == (
            2, ["unsupported manifest URI scheme: gopher"])
        assert run.steps[-1] == "load manifest"
        assert run.built == []

    def test_its_config_is_the_providers_block_of_the_app_config(
            self, tmp_path):
        """There is no project: what the manager holds as its config is
        what boxman.yml says of the provider."""
        run = _run(tmp_path, "import-image",
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///session\n")
        assert run.at_handler.config == {"uri": "qemu:///session"}
        assert run.built == [("libvirt", {
            "uri": "qemu:///session", "runtime": "local", **SUDO_LISTS})]

    @pytest.mark.parametrize("app_config", [
        "runtime: local\n", "runtime: local\nproviders:\n  virtualbox: {}\n"],
        ids=["no-providers", "another-providers"])
    def test_without_a_block_for_the_provider_its_config_is_empty(
            self, tmp_path, app_config):
        run = _run(tmp_path, "import-image --provider", app_config=app_config)
        assert run.at_handler.config == {}

    def test_it_is_bound_with_no_project_and_never_allowed_to_recreate(
            self, tmp_path):
        run = _run(tmp_path, "import-image", flags=("--runtime", "docker"))
        assert "bind project (allow_recreate=False)" in run.steps
        assert run.at_handler.config == {}
        (_provider, block), = run.built
        assert block["runtime_container"] == "boxman-libvirt-default"


class TestTheOrderOfTheTwoConfigs:

    def test_a_missing_conf_is_reported_before_the_app_config_is_looked_at(
            self, tmp_path):
        """So the default boxman.yml is not created for a command that
        cannot run, nor is the cache directory."""
        run = _run(tmp_path, "up", conf=None, app_config=DEFAULT_PATH)
        assert run.status == 2
        assert run.errors == [f"project config not found: {run.conf}"]
        assert not run.default_app_config.exists()
        assert not (run.home / ".config").exists()

    def test_an_invalid_conf_is_reported_before_an_invalid_app_config(
            self, tmp_path):
        run = _run(tmp_path, "up", conf="project: [unclosed\n",
                   app_config="runtime: [unclosed\n")
        assert run.status == 2
        assert len(run.errors) == 1
        assert run.errors[0].startswith(f"invalid YAML in {run.conf}: ")

    @pytest.mark.parametrize("name", ["up", "ps", "conf", "storage pools"])
    def test_the_command_lines_runtime_wins_over_the_app_configs(
            self, tmp_path, name):
        run = _run(tmp_path, name, app_config="runtime: docker\n",
                   flags=("--runtime", "local"))
        assert run.at_handler.runtime == "local"

    @pytest.mark.parametrize("name", ["up", "ps", "conf", "storage pools"])
    def test_an_app_config_that_names_no_runtime_means_the_local_one(
            self, tmp_path, name):
        run = _run(tmp_path, name, app_config="ssh: {}\n")
        assert run.at_handler.runtime == "local"

    @pytest.mark.parametrize("name", ["up", "ps", "conf"])
    def test_the_runtime_keeps_the_name_it_was_given(self, tmp_path, name):
        """`docker` is not turned into `docker-compose` on the manager."""
        run = _run(tmp_path, name, flags=("--runtime", "docker"))
        assert run.at_handler.runtime == "docker"


class TestWhichProvidersAreGivenASession:

    def test_every_provider_the_project_names_in_that_order(self, tmp_path):
        run = _run(tmp_path, "up", conf=TWO_PROVIDERS)
        assert run.ending == "returned"
        assert run.steps == [
            *PROJECT, "read app config", "load_app_config", "runtime = local",
            "create runtime local", "reconcile workdirs",
            "bind project (allow_recreate=False)",
            *guards_of("libvirt", "virtualbox"),
            *sessions_of("libvirt", "virtualbox"), "precheck", "ensure_ready",
            "handler"]
        assert list(run.at_handler.sessions) == ["libvirt", "virtualbox"]

    def test_and_the_provider_of_a_cluster_that_names_its_own(self, tmp_path):
        run = _run(tmp_path, "up", conf=A_CLUSTERS_OWN_PROVIDER)
        assert list(run.at_handler.sessions) == ["libvirt", "virtualbox"]

    def test_libvirt_for_a_project_that_names_none(self, tmp_path):
        run = _run(tmp_path, "up", conf=NO_PROVIDER_SECTION)
        assert run.built == [("libvirt", {"runtime": "local", **SUDO_LISTS})]

    def test_one_refused_stops_them_all(self, tmp_path):
        """Each is asked whether it runs under the runtime before any
        session is built."""
        run = _run(tmp_path, "up", conf=TWO_PROVIDERS,
                   flags=("--runtime", "docker"))
        assert (run.status, run.errors) == (2, [VIRTUALBOX_REFUSED])
        assert run.built == []
        assert run.steps[-2:] == ["guard libvirt", "guard virtualbox"]

    def test_a_session_with_no_check_of_its_config_is_registered_unchecked(
            self, tmp_path):
        # up's own checks ask the libvirt session to check the networks,
        # which a session with only the config surface cannot
        run = _run(tmp_path, "down", session_checks_itself=False)
        assert "validate session" not in run.steps
        (session,) = run.at_handler.sessions.values()
        assert session.project_context == run.at_handler.manager.project_context()


class TestWhatASessionIsBuiltWith:

    def test_it_is_told_its_project_before_it_checks_its_config(
            self, tmp_path):
        run = _run(tmp_path, "up")
        assert run.session_had_context == [True]

    def test_the_app_config_is_the_default_the_project_wins_the_runtime_is_added(
            self, tmp_path):
        run = _run(tmp_path, "up",
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///session\n    use_sudo: true\n"
                              "    sudo_skip_commands: [virsh]\n",
                   flags=("--runtime", "docker"))
        assert run.built == [("libvirt", {
            "uri": "qemu:///session",
            "use_sudo": False,
            "runtime": "docker-compose",
            "runtime_container": "boxman-libvirt-pairs",
            "sudo_skip_commands": ["virsh"],
            "force_sudo_commands": []})]

    def test_a_projects_own_runtime_keys_win_over_the_runtimes(self, tmp_path):
        """The project's block is laid over the app config's after the
        runtime has added its keys, so a project that names a runtime in
        its provider block is believed."""
        run = _run(tmp_path, "up", conf=OWN_RUNTIME,
                   flags=("--runtime", "docker"))
        (_provider, block), = run.built
        assert (block["runtime"], block["runtime_container"]) == ("local", "mine")

    def test_conf_is_shown_the_same_merge_for_the_primary_provider(
            self, tmp_path):
        run = _run(tmp_path, "conf", conf=OWN_RUNTIME,
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///session\n")
        assert run.at_handler.kwargs["merged_provider"] == {
            "uri": "qemu:///session",
            "use_sudo": False,
            "runtime": "local",
            "runtime_container": "mine",
            **SUDO_LISTS}

    def test_conf_is_shown_the_first_provider_the_project_names(self, tmp_path):
        run = _run(tmp_path, "conf", conf=TWO_PROVIDERS,
                   app_config="runtime: local\nproviders:\n  virtualbox:\n"
                              "    vboxmanage: /opt/vbox\n")
        assert run.at_handler.kwargs["merged_provider"] == {
            "use_sudo": False, "runtime": "local", **SUDO_LISTS}

    def test_each_sessions_config_is_the_projects_with_its_own_block_merged(
            self, tmp_path):
        """The other providers' blocks are the project's as written, and
        the project's config on the manager is left as it was."""
        run = _run(tmp_path, "up", conf=TWO_PROVIDERS,
                   app_config="runtime: local\nproviders:\n  libvirt:\n"
                              "    uri: qemu:///session\n")
        libvirt, virtualbox = run.session_configs
        assert libvirt["provider"] == {
            "libvirt": {"uri": "qemu:///session", "use_sudo": False,
                        "runtime": "local", **SUDO_LISTS},
            "virtualbox": {"headless": True}}
        assert virtualbox["provider"] == {
            "libvirt": {"use_sudo": False},
            "virtualbox": {"headless": True, "runtime": "local", **SUDO_LISTS}}
        project = run.at_handler.config
        assert project["provider"] == {
            "libvirt": {"use_sudo": False}, "virtualbox": {"headless": True}}
        for config in run.session_configs:
            assert config is not project
            assert {key: value for key, value in config.items()
                    if key != "provider"} == {
                key: value for key, value in project.items()
                if key != "provider"}

    def test_a_provider_only_a_cluster_names_gets_a_block_in_its_config(
            self, tmp_path):
        run = _run(tmp_path, "up", conf=A_CLUSTERS_OWN_PROVIDER)
        _libvirt, virtualbox = run.session_configs
        assert virtualbox["provider"] == {
            "libvirt": {"use_sudo": False},
            "virtualbox": {"runtime": "local", **SUDO_LISTS}}


# ---------------------------------------------------------------------------
# Oddities, kept as they are
# ---------------------------------------------------------------------------

class TestOddities:
    """
    Things the CLI does that it probably should not. Each is pinned here as
    it is, so that restructuring ``main()`` cannot change it by accident;
    the change that fixes one flips its test.
    """

    @pytest.mark.parametrize("conf, where, said", [
        (VIRTUALBOX, "guard virtualbox", VIRTUALBOX_REFUSED),
        (WARPDRIVE, "create session warpdrive", UNKNOWN_PROVIDER)],
        ids=["a-refused-provider", "an-unknown-provider"])
    def test_oddity_1_fixed_snapshot_log_says_why_it_builds_no_session(
            self, tmp_path, conf, where, said):
        """`snapshot log` silences the log before its setup, and these two
        failures were logged and exited on the spot: exit 2, nothing said.
        They are raised now, and main() says them, as `snapshot list` on
        the same project is told."""
        flags = ("--runtime", "docker") if conf is VIRTUALBOX else ()
        told = _run(tmp_path / "log", "snapshot log", conf=conf, flags=flags)
        assert (told.status, told.errors) == (2, [said])
        assert told.steps[-1] == where

        listed = _run(tmp_path / "list", "snapshot list", conf=conf,
                      flags=flags)
        assert (listed.status, listed.errors) == (2, [said])

    def test_oddity_2_fixed_ps_json_says_that_an_empty_mapping_names_no_project(
            self, tmp_path):
        """`ps --json` silences the log around all of its work, and the
        check for an empty project logged its refusal there: exit 1, nothing
        said. The refusal is raised now, and said as plain `ps` says it."""
        silent = _run(tmp_path / "json", "ps --json", conf="{}\n")
        assert (silent.status, silent.errors) == (2, [names_no_project(silent)])

        told = _run(tmp_path / "plain", "ps", conf="{}\n")
        assert (told.status, told.errors) == (2, [names_no_project(told)])

    @pytest.mark.parametrize("name", ["up", "ps", "conf", "storage pools"])
    def test_oddity_3_fixed_an_app_config_missing_where_it_was_named_is_one_line(
            self, tmp_path, name):
        """It was a FileNotFoundError out of main(), exit 1. It is a
        ConfigError now: one line naming the path, exit 2."""
        run = _run(tmp_path, name, app_config=None)
        assert (run.status, run.raised) == (2, None)
        assert run.errors == [f"boxman config not found: {run.app_config}"]

    @pytest.mark.parametrize("conf", ["", "# nothing but a comment\n"],
                             ids=["empty", "only-a-comment"])
    def test_oddity_4_fixed_an_empty_conf_is_an_empty_mapping(self, tmp_path, conf):
        """It was an AttributeError out of main(), after the rendered copy
        had been written. The load takes it for the empty mapping now, which
        goes as oddity 5 says: it names no project, and `up` refuses it."""
        run = _run(tmp_path, "up", conf=conf)
        assert (run.status, run.errors) == (2, [names_no_project(run)])
        assert run.at_handler is None
        assert run.rendered.is_file()

    @every_case()
    def test_oddity_5_fixed_every_verb_that_loads_a_project_refuses_an_empty_mapping(
            self, tmp_path, case):
        """`run`, `ssh`, `exec`, `ps` and `conf` said there was no project
        config, naming conf.yml whatever the file was called, and exited 1;
        every other verb carried on to its handler with an empty project.
        Every verb that loads the project config now refuses it, naming the
        file and the key it lacks, exit 2."""
        run = Run(tmp_path, list(case.argv), case.handler, conf="{}\n")
        if SHAPE[case.handler] in WITHOUT_A_PROJECT:
            assert (run.status, run.errors) == (0, [])
            assert run.at_handler is not None
        else:
            assert (run.status, run.errors) == (2, [names_no_project(run)])
            assert run.at_handler is None

    def test_oddity_6_conf_shows_a_container_no_session_is_given(
            self, tmp_path):
        """Under the docker runtime `conf` never tells the runtime which
        project it serves, so it shows the container of no project. A
        session of the same project is given the project's."""
        shown = _run(tmp_path / "conf", "conf", flags=("--runtime", "docker"))
        assert shown.at_handler.kwargs["merged_provider"][
            "runtime_container"] == "boxman-libvirt-default"
        assert not any(step.startswith("bind project") for step in shown.steps)

        built = _run(tmp_path / "up", "up", flags=("--runtime", "docker"))
        (_provider, block), = built.built
        assert block["runtime_container"] == "boxman-libvirt-pairs"

    @pytest.mark.parametrize("name", ["up", "snapshot list", "destroy"])
    def test_oddity_7_fixed_a_provider_is_refused_before_the_runtime_is_readied(
            self, tmp_path, name):
        """The docker runtime had been made, bound, given its workdirs and,
        for all but `destroy`, started, by the time virtualbox was told it
        does not run under it. It is made and bound, which does nothing,
        and virtualbox is refused there."""
        run = _run(tmp_path, name, conf=VIRTUALBOX,
                   flags=("--runtime", "docker"))
        assert (run.status, run.errors) == (2, [VIRTUALBOX_REFUSED])
        assert run.steps[-1] == "guard virtualbox"
        assert run.steps[-2].startswith("bind project")
        assert "prepare workdirs" not in run.steps
        assert "ensure_ready" not in run.steps
        assert run.built == []

    def test_oddity_8_fixed_a_provider_block_left_empty_is_an_empty_block(
            self, tmp_path):
        """``libvirt:`` with nothing under it. `conf` read the block as it
        was and failed with an AttributeError; the load makes it the empty
        mapping now. A session is built with an empty block for it, as
        before."""
        shown = _run(tmp_path / "conf", "conf", conf=AN_EMPTY_BLOCK)
        assert (shown.status, shown.errors) == (0, [])

        built = _run(tmp_path / "up", "up", conf=AN_EMPTY_BLOCK)
        assert built.status == 0
        assert built.built == [("libvirt", {"runtime": "local", **SUDO_LISTS})]

    @pytest.mark.parametrize("name", ["conf", "up"])
    def test_oddity_9_fixed_a_provider_section_left_empty_is_libvirt(
            self, tmp_path, name):
        """``provider:`` with nothing under it was an AttributeError out of
        `conf` and `up`; the load makes it the empty mapping now, which
        means libvirt, as leaving the section out altogether does."""
        run = _run(tmp_path, name, conf=AN_EMPTY_PROVIDER_SECTION)
        assert (run.status, run.errors) == (0, [])
        left_out = _run(tmp_path / "left-out", name, conf=LIBVIRT.replace(
            "provider:\n" + _BLOCK, ""))
        assert (run.steps, run.built) == (left_out.steps, left_out.built)

    @pytest.mark.parametrize("conf", [AN_EMPTY_BLOCK, AN_EMPTY_PROVIDER_SECTION],
                             ids=["block", "section"])
    @pytest.mark.parametrize("name", ["conf", "up"])
    def test_an_unknown_runtime_is_said_before_oddities_8_and_9_are_met(
            self, tmp_path, name, conf):
        """The runtime is made before the project's provider block is
        read. Oddities 8 and 9 are fixed, so it is the one fault these
        projects have left, and it is reported."""
        run = _run(tmp_path, name, conf=conf, app_config="runtime: podman\n")
        assert (run.status, run.errors) == (2, [UNKNOWN_RUNTIME])

    @pytest.mark.parametrize("name, flags", [
        ("up", ()), ("up", ("-vvv",)), ("import-image --provider", ()),
        ("conf", ())],
        ids=["up", "up-vvv", "import-image", "conf"])
    def test_oddity_10_fixed_an_app_config_with_providers_left_empty_has_none(
            self, tmp_path, name, flags):
        """``providers:`` with nothing under it in boxman.yml was an
        AttributeError out of main(), where leaving it out altogether means
        no provider has settings there. The app config's load makes it the
        empty section now, which goes as leaving it out does."""
        run = _run(tmp_path, name, flags=flags,
                   app_config="runtime: local\nproviders:\n")
        assert (run.status, run.raised, run.errors) == (0, None, [])
        left_out = _run(tmp_path / "left-out", name, flags=flags,
                        app_config="runtime: local\n")
        assert (run.steps, run.built) == (left_out.steps, left_out.built)
        assert run.at_handler.app_config == {"runtime": "local", "providers": {}}

    @pytest.mark.parametrize("name", ["ps", "storage pools", "create-templates"])
    def test_which_the_verbs_that_build_no_session_never_meet(
            self, tmp_path, name):
        """Of oddity 10: nothing reads the section before their handler."""
        run = _run(tmp_path, name, app_config="runtime: local\nproviders:\n")
        assert (run.status, run.raised) == (0, None)

    def test_and_conf_then_says_an_unknown_runtime(self, tmp_path):
        """Of oddity 10: `conf` reads the section before the runtime is
        made, and failed there, saying nothing of the runtime. With it
        fixed, the runtime is the one fault left, and it is said."""
        run = _run(tmp_path, "conf", app_config="runtime: podman\nproviders:\n")
        assert (run.status, run.raised, run.errors) == (2, None, [UNKNOWN_RUNTIME])


# ---------------------------------------------------------------------------
# The harness itself
# ---------------------------------------------------------------------------

class TestNothingOfTheUsersIsTouched:

    def test_home_is_the_tests_own(self, tmp_path):
        assert os.path.expanduser("~") == str(tmp_path / "home")

    def test_the_default_app_config_is_written_under_it(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
        run = _run(tmp_path, "ps", app_config=DEFAULT_PATH)
        assert run.default_app_config == (
            tmp_path / "home" / ".config" / "boxman" / "boxman.yml")
        assert "virsh_cmd: virsh\n" in run.default_app_config.read_text()

    def test_a_run_puts_back_what_it_replaced(self, tmp_path):
        def state():
            return (BoxmanManager.up, app.create_session,
                    app.read_boxman_config, app.make_default_boxman_config,
                    os.getcwd(), list(sys.argv),
                    {name: os.environ.get(name) for name in CONF_ENVIRONMENT})
        before = state()
        _run(tmp_path, "up")
        assert state() == before
