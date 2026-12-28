#!/usr/bin/env python

from __future__ import annotations

import contextlib
import enum
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass

import jinja2
import yaml

import boxman
from boxman import log
from boxman.exceptions import (
    BoxmanError,
    CapabilityError,
    ConfigError,
    ImageImportError,
)
from boxman.loggers.logger import (
    set_color,
    set_quiet,
    set_verbosity,
    streams_kept,
    suppressed,
    to_stderr,
)
from boxman.manager import BoxmanManager
from boxman.manager_parts.config import checked_app_config
from boxman.providers import (
    PROVIDERS,
    create_session,
    effective_provider_config,
    primary_provider_type,
    provider_spec,
)
from boxman.providers.libvirt.import_image import (
    ImageImporter,
    normalise_provider_name,
)
from boxman.runtime import DEFAULT_RUNTIME, canonical_runtime_name
from boxman.scripts.cli_parser import parse_args, resolve_verbosity
from boxman.utils.config_diagnostics import (
    template_config_error,
    yaml_config_error,
)
from boxman.utils.jinja_env import create_jinja_env
from boxman.utils.shell import interrupt_on_signals

#: What a user is told when a provider is paired with a runtime it does not
#: run under, by provider. ``{runtime}`` is the runtime's name as it was given.
#: Which runtimes a provider runs under is not here but in its spec.
_RUNTIME_REFUSALS = {
    # The docker-compose PROVIDER shells out to `docker compose` on the
    # host; the `docker-compose` RUNTIME is libvirt-in-a-container (a
    # different axis). The message keeps the two from being confused.
    'docker-compose': (
        "the docker-compose provider requires runtime 'local' "
        "(got '{runtime}'). The 'docker-compose' runtime "
        "is libvirt-in-a-container — a different setting; see "
        "doc/docker-compose-provider/config-schema.md."),
    # VirtualBox is a host-local hypervisor: ``VBoxManage`` must run directly
    # on the host and cannot be driven through a container runtime.
    'virtualbox': (
        "the 'virtualbox' provider only supports the 'local' runtime, "
        "but the resolved runtime is '{runtime}'. Remove the --runtime "
        "flag / the 'runtime:' setting in boxman.yml, or set it to 'local'."),
}


def ensure_provider_runs_under(provider_type: str, runtime: str) -> None:
    """
    Guard: refuse a provider under a runtime it does not run under.

    The runtimes a provider runs under are in its spec
    (:attr:`boxman.providers.ProviderSpec.runtimes`). A provider the registry
    does not know is not refused here: building its session is, with the
    list of the providers there are.

    Args:
        provider_type: The provider's name.
        runtime: The resolved runtime name as it was given (``local``,
            ``docker``, ``docker-compose``, or a name boxman does not know).

    Raises:
        ConfigError: If the provider does not run under *runtime*.
    """
    spec = provider_spec(provider_type)
    if spec is None or canonical_runtime_name(runtime) in spec.runtimes:
        return
    refusal = _RUNTIME_REFUSALS.get(provider_type)
    if refusal is None:
        # a provider with no wording of its own
        raise ConfigError(
            f"the '{provider_type}' provider does not run under the "
            f"'{runtime}' runtime (it runs under: "
            f"{', '.join(sorted(spec.runtimes))}).")
    raise ConfigError(refusal.format(runtime=runtime))


def ensure_virtualbox_runtime_is_local(runtime: str) -> None:
    """
    Guard: the VirtualBox provider only supports the ``local`` runtime.

    :func:`ensure_provider_runs_under` for ``virtualbox``, under the name it
    has always had.

    Args:
        runtime: The resolved runtime name (e.g. ``local``, ``docker``).

    Raises:
        ConfigError: If *runtime* is anything other than ``local``.
    """
    ensure_provider_runs_under('virtualbox', runtime)


def _default_boxman_config() -> dict:
    """
    Return the default boxman application configuration.

    Uses system paths for virt-install, virt-clone, virt-sysprep, and virsh
    (resolved via ``shutil.which`` by libvirt's
    :attr:`~boxman.providers.ProviderSpec.app_defaults`), with verbose and
    use_sudo both set to False.
    """
    return {
        "runtime": DEFAULT_RUNTIME,
        "runtime_config": {
            "runtime_container": "boxman-libvirt-default",
        },
        "ssh": {
            "authorized_keys": [],
        },
        "cache": {
            "enabled": True,
            "cache_dir": "~/.cache/boxman/images",
        },
        # each provider's own defaults; today only libvirt has any
        "providers": {
            name: spec.app_defaults()
            for name, spec in PROVIDERS.items()
            if spec.app_defaults is not None
        },
    }


def load_boxman_config(path: str) -> dict:
    """
    Load the boxman configuration from the specified path.

    The file is rendered as a Jinja2 template (supporting ``{{ env() }}``,
    ``{{ env_required() }}``, ``{{ env_is_set() }}``) before being parsed
    as YAML.

    If *path* points to the default location
    (``~/.config/boxman/boxman.yml``) and the file does not exist, a new
    file is created with sensible defaults (system paths for libvirt
    tools, ``verbose: False``, ``use_sudo: False``). The CLI reads it with
    :func:`read_boxman_config` instead, and writes the default once what the
    config alone refuses has been refused.

    Each block read as a mapping is checked, and an empty file or block
    made ``{}``, by :func:`~boxman.manager_parts.config.checked_app_config`:
    one that is something else is a :class:`ConfigError` naming *path* and
    the block.

    :param path: The path to the configuration file
    :return: The configuration dictionary
    :raises ConfigError: naming the file, for one that is not there (at any
        other path), is not a file, or cannot be read. They were a
        ``FileNotFoundError``, ``PermissionError`` or ``UnicodeDecodeError``
        traceback, exit 1.
    """
    expanded = os.path.expanduser(path)
    default_path = os.path.expanduser("~/.config/boxman/boxman.yml")

    if not os.path.exists(expanded):
        # Only auto-create when using the default location
        if os.path.abspath(expanded) == os.path.abspath(default_path):
            return make_default_boxman_config()
        raise ConfigError(f"boxman config not found: {expanded}")
    if not os.path.isfile(expanded):
        # a directory where it belongs, the default location included
        raise ConfigError(f"boxman config {expanded} is not a file")

    # Render as Jinja2 template to resolve {{ env() }} etc.
    config_dir = os.path.dirname(os.path.abspath(expanded))
    config_filename = os.path.basename(expanded)

    jinja_env = create_jinja_env(config_dir)
    try:
        template = jinja_env.get_template(config_filename)
        rendered = template.render(environ=os.environ)
    except ConfigError:
        # env_required() raises a typed error naming the variable.
        raise
    except jinja2.TemplateError as exc:
        raise template_config_error(exc, expanded) from exc
    except (OSError, UnicodeDecodeError) as exc:
        # a file this user may not read, or one that is not text
        raise ConfigError(
            f"boxman config {expanded} cannot be read: "
            f"{getattr(exc, 'strerror', None) or exc}") from exc

    try:
        config = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:
        raise yaml_config_error(exc, expanded) from exc
    return checked_app_config(config, expanded)


def read_boxman_config(path: str) -> tuple[dict, bool]:
    """
    boxman.yml at *path*, as :func:`load_boxman_config` loads it, with
    nothing written: when nothing is at the default location, the default
    config and True, for the caller to write once it knows the command goes
    on (:func:`make_default_boxman_config`); otherwise the file's, and
    False.

    :raises ConfigError: as :func:`load_boxman_config` does.
    """
    expanded = os.path.expanduser(path)
    default_path = os.path.expanduser("~/.config/boxman/boxman.yml")
    if (not os.path.exists(expanded)
            and os.path.abspath(expanded) == os.path.abspath(default_path)):
        return _default_boxman_config(), True
    return load_boxman_config(expanded), False


def make_default_boxman_config() -> dict:
    """Write the default boxman.yml at its default location,
    ``~/.config/boxman/boxman.yml``, and return it."""
    default_path = os.path.expanduser("~/.config/boxman/boxman.yml")
    os.makedirs(os.path.dirname(default_path), exist_ok=True)
    config = _default_boxman_config()
    with open(default_path, "w") as fobj:
        yaml.dump(config, fobj, default_flow_style=False)
    log.info(f"created default boxman config at {default_path}")
    return config


#: Handlers whose ``--force`` already means "destroy the VMs that are there
#: and start over", and which therefore also authorise recreating the
#: runtime container while guests run inside it (#164 FB-2).
#:
#: Named rather than tested inline because ``force`` is a dest several
#: unrelated subcommands share: ``snapshot take --overwrite`` and
#: ``create-templates --force`` set it too, and neither asks to destroy a
#: running guest.
FORCE_AUTHORISES_RECREATE = ('provision', 'up')


class Needs(enum.IntEnum):
    """
    How far the setup goes before a handler runs. Each level includes the
    ones before it; :func:`_run` has the steps of each.

    The level also says how the command ends once the handler has returned:
    below :attr:`SESSIONS` with ``sys.exit(0)``, at :attr:`SESSIONS` by
    returning to :func:`main`'s caller.
    """
    #: a manager, with no project config
    NOTHING = 0
    #: the project's ``conf.yml``, rendered and loaded; it must name its
    #: project (``project:``)
    PROJECT = 1
    #: boxman.yml as well, and from it the name of the runtime
    APP = 2
    #: the runtime bound to the project, for a command that only looks
    RUNTIME = 3
    #: the runtime prepared for work: a workdir another runtime used is
    #: asked about, the runtime is bound, given the workdirs, and started.
    #: What the config alone can refuse is refused before the last two.
    READY = 4
    #: a session for every provider the project uses
    SESSIONS = 5


def _require_tasks(manager: BoxmanManager, args) -> None:
    """``run`` has something to run: the project's ``tasks:``, or ``--cmd``.
    ``--list`` only lists them, and may find none.

    Raises:
        ConfigError: there is neither, before anything runs.
    """
    if not manager.config.get("tasks") and not getattr(args, "cmd", None):
        if not getattr(args, "list_tasks", False):
            raise ConfigError(
                "no 'tasks' section found in conf.yml. "
                "Define tasks or use --cmd for ad-hoc commands."
            )


def _merged_primary_provider(manager: BoxmanManager, boxman_config: dict) -> dict:
    """``conf`` shows the primary provider's config as a session is given
    it. The runtime is made for the keys it adds, and is not bound to the
    project."""
    provider_type = primary_provider_type(manager.config)
    return {'merged_provider': effective_provider_config(
        provider_type, boxman_config.get('providers', {}),
        manager.config.get('provider', {}),
        manager.get_provider_config_with_runtime)}


def _providers_of_the_project(manager: BoxmanManager, args,
                              boxman_config: dict) -> list[str]:
    """Every provider the project declares, the primary one first."""
    provider_type = primary_provider_type(manager.config)
    provider_types = (
        list(manager.config.get('provider', {}).keys()) or [provider_type]
    )
    # Also cover any cluster-level ``provider:`` override so a mixed
    # config fails fast with the friendly registry error (exit 2)
    # instead of a mid-provision traceback when a cluster resolves
    # to a provider no session was built for.
    for cluster_name in (manager.config.get('clusters') or {}):
        cluster_type = manager.provider_type_for_cluster(cluster_name)
        if cluster_type not in provider_types:
            provider_types.append(cluster_type)
    return provider_types


def _provider_of_the_image(manager: BoxmanManager, args,
                           boxman_config: dict) -> list[str]:
    """``import-image`` has no project. Its one provider is the one named on
    the command line, else the manifest's, and boxman.yml's block for that
    provider stands in for the project config."""
    if args.provider:
        provider_type = args.provider
    else:
        # Fetch the manifest (file:// or http(s)://) once to discover
        # the provider type. The downloaded path is reused below to
        # avoid re-fetching the manifest in the provider session.
        try:
            manifest, manifest_local_path = ImageImporter.load_manifest_from_uri(
                args.manifest_uri)
        except ValueError as exc:
            # as the session says it, when --provider saves this look
            raise ImageImportError(str(exc)) from exc
        provider_type = manifest['provider']
        # Stash the resolved local path so the session reuses it.
        args.manifest_local_path = manifest_local_path

    # The manifest schema accepts the provider name in any case --
    # validation lowercases before comparing -- so normalise before
    # it is used as a lookup key. A manifest saying 'LibVirt'
    # validated and then raised KeyError against boxman.yml and the
    # provider registry (#164 F1).
    provider_type = normalise_provider_name(provider_type)

    # fetch the provider configuration from the boxman config. Both
    # levels are optional: a boxman.yml without a 'providers:'
    # section, or without a block for this provider, leaves the
    # session on its documented defaults (qemu:///system for
    # libvirt) rather than raising a bare KeyError (#164 F1).
    manager.config = (boxman_config.get('providers') or {}).get(
        provider_type) or {}
    return [provider_type]


@dataclass(frozen=True)
class Verb:
    """
    What a handler is given before it runs: a row of :data:`VERBS`.

    Attributes:
        needs: How far the setup goes.
        project: ``'required'`` for a handler that works on a project;
            ``'optional'`` for one that uses ``conf.yml`` when it is there
            and asks this host's libvirt when it is not; ``'none'`` for one
            that has no project although it needs more than
            :attr:`Needs.NOTHING`.
        skip: The steps of :attr:`Needs.READY` the handler does without:
            ``'reconcile'``, the question about a workdir another runtime
            used, and ``'ensure_ready'``, starting the runtime.
        precheck: The handler's own refusals of the config and the
            arguments: called with the manager and the arguments once every
            step before the start has been taken (the sessions built, the
            capability checked), before the default boxman.yml is written
            and the runtime started. It makes, writes and runs nothing, so
            a command it ends has acted on nothing. The handler may make the
            same checks again; they give the same answer.
        extra: Called with the manager and the app config once the runtime
            is named. Returns keyword arguments for the handler.
        providers: Called with the manager, the arguments and the app config
            once the runtime is bound, before it is given the workdirs or
            started. Returns the providers to build a session for.
        capability: What the provider of a cluster must have for the handler
            to work on it, one of :data:`boxman.providers.CAPABILITIES`;
            None for a handler that needs none. What follows from it is in
            :func:`_refuse_what_no_cluster_can_do`.
        uses_workspace_files: The handler uses the files boxman keeps for
            the project's VMs and containers: the ssh key pair,
            ``ssh_config``, a compose cluster's ``docker-compose.yml`` and
            ``snapshots.json``. Those a boxman before #294's fix left
            elsewhere are copied where boxman now looks
            (``adopt_files_left_by_split``) just before it runs, once
            nothing has refused it; a handler that only shows things leaves
            the workspace as it is.
    """
    needs: Needs
    project: str = 'required'
    skip: frozenset[str] = frozenset()
    precheck: Callable | None = None
    extra: Callable | None = None
    providers: Callable = _providers_of_the_project
    capability: str | None = None
    uses_workspace_files: bool = False


#: The precheck of a verb that acts on the project's VMs, or on those
#: ``--cluster`` and ``--vms`` select: a cluster with no workdir, or a name
#: the project does not have, is refused.
_SELECTED = BoxmanManager.vm_selection_checks

#: What each handler the CLI dispatches to is given, by the name the parser
#: sets with ``set_defaults(handler='<name>')``: one row per handler. A
#: sub-command whose handler has no row here is refused.
VERBS: dict[str, Verb] = {
    # a manager is all they use
    'list_projects': Verb(Needs.NOTHING),
    'push_image': Verb(Needs.NOTHING),
    'inspect_image': Verb(Needs.NOTHING),

    # the project, with no runtime and no provider session
    'ssh_session': Verb(Needs.PROJECT, uses_workspace_files=True),
    # (the docker-compose session it uses is created on demand)
    'exec_container': Verb(Needs.PROJECT, uses_workspace_files=True),
    'run_task': Verb(Needs.PROJECT, precheck=_require_tasks,
                     uses_workspace_files=True),

    'show_conf': Verb(Needs.APP, extra=_merged_primary_provider),

    # viewers: the same app config and runtime as the working verbs, so
    # that they look where those work
    'ps': Verb(Needs.RUNTIME),
    # libvirt's storage pools, with or without a project (#277)
    'storage_pools': Verb(Needs.RUNTIME, project='optional'),

    # tears the runtime's resources down without starting it first
    'destroy_runtime': Verb(Needs.READY, skip=frozenset({'ensure_ready'})),
    'create_templates': Verb(Needs.READY),

    # No question about a workdir it is about to remove: prompting would be
    # absurd, especially with -y. And it starts the runtime itself, as far
    # as it can, so that it still works when the runtime is broken or
    # unreachable.
    'destroy': Verb(Needs.SESSIONS,
                    skip=frozenset({'reconcile', 'ensure_ready'}),
                    precheck=BoxmanManager.teardown_checks,
                    uses_workspace_files=True),
    'import_image': Verb(Needs.SESSIONS, project='none',
                         providers=_provider_of_the_image),
    # their checks of the config alone, made before the start
    'provision': Verb(Needs.SESSIONS, precheck=BoxmanManager.provision_checks,
                      uses_workspace_files=True),
    'up': Verb(Needs.SESSIONS, precheck=BoxmanManager.up_checks,
               uses_workspace_files=True),
    'update': Verb(Needs.SESSIONS, capability='update',
                   precheck=BoxmanManager.update_checks,
                   uses_workspace_files=True),
    'down': Verb(Needs.SESSIONS, precheck=_SELECTED, uses_workspace_files=True),
    'deprovision': Verb(Needs.SESSIONS, precheck=BoxmanManager.teardown_checks,
                        uses_workspace_files=True),
    # the VMs --cluster and --vms select, checked before the start; a compose
    # cluster's snapshots are recorded in its snapshots.json
    'snapshot_take': Verb(Needs.SESSIONS, capability='snapshots',
                          precheck=BoxmanManager.snapshot_take_checks,
                          uses_workspace_files=True),
    'snapshot_list': Verb(Needs.SESSIONS, capability='snapshots',
                          precheck=_SELECTED, uses_workspace_files=True),
    'snapshot_log': Verb(Needs.SESSIONS, capability='snapshot-chains',
                         precheck=_SELECTED),
    'snapshot_restore': Verb(Needs.SESSIONS, capability='snapshots',
                             precheck=_SELECTED, uses_workspace_files=True),
    'snapshot_delete': Verb(Needs.SESSIONS, capability='snapshots',
                            precheck=BoxmanManager.snapshot_delete_checks,
                            uses_workspace_files=True),
    'snapshot_collapse': Verb(Needs.SESSIONS, capability='snapshot-chains',
                              precheck=_SELECTED),
    'snapshot_prune': Verb(Needs.SESSIONS, capability='snapshot-chains',
                           precheck=_SELECTED),
    'storage_df': Verb(Needs.SESSIONS, capability='storage',
                       precheck=_SELECTED),
    'storage_trim': Verb(Needs.SESSIONS, capability='storage',
                         precheck=_SELECTED),
    'storage_compact': Verb(Needs.SESSIONS, capability='storage',
                            precheck=_SELECTED),
    'storage_optimize': Verb(Needs.SESSIONS, capability='storage',
                             precheck=_SELECTED),
    'storage_compress_snapshots': Verb(Needs.SESSIONS, capability='storage',
                                       precheck=_SELECTED),
    # a compose cluster is paused and started by its docker-compose.yml
    'suspend_vm': Verb(Needs.SESSIONS, precheck=_SELECTED,
                       uses_workspace_files=True),
    'resume_vm': Verb(Needs.SESSIONS, precheck=_SELECTED,
                      uses_workspace_files=True),
    'save_vm': Verb(Needs.SESSIONS, precheck=_SELECTED,
                    uses_workspace_files=True),
    'start_vm': Verb(Needs.SESSIONS, precheck=_SELECTED,
                     uses_workspace_files=True),
    'finish_install': Verb(Needs.SESSIONS, capability='install-media',
                           precheck=BoxmanManager.finish_install_targets),
    'pxe_boot': Verb(Needs.SESSIONS, capability='install-media'),
    # the lab the project has, checked before the start
    'netlab_deploy': Verb(Needs.SESSIONS,
                          precheck=BoxmanManager.netlab_deploy_checks),
    'netlab_destroy': Verb(Needs.SESSIONS,
                           precheck=BoxmanManager.netlab_checks),
    'netlab_inspect': Verb(Needs.SESSIONS,
                           precheck=BoxmanManager.netlab_checks),
    # prints a node's ssh command, which the lab and the arguments decide:
    # the project, with no runtime and no provider session, as for ssh
    'netlab_ssh': Verb(Needs.PROJECT),
}

#: Names of the :class:`BoxmanManager` methods the CLI may dispatch to: the
#: handlers with a row in :data:`VERBS`. :func:`_run` resolves the bound
#: method with ``getattr`` at dispatch time, so decorating or aliasing a
#: handler method can never silently break dispatch (the old
#: ``args.func is BoxmanManager.x`` identity comparisons did).
_CLI_HANDLERS = frozenset(VERBS)


def main():
    """
    CLI entry point.

    Thin wrapper that translates any :class:`~boxman.exceptions.BoxmanError`
    into a clean ``log.error`` + exit 2 instead of surfacing a traceback.
    This covers config-schema errors (:class:`~boxman.exceptions.ConfigError`,
    e.g. an unsupported ``version:`` or an invalid v2.0 cluster) as well as
    operational failures on the docker-compose path — a service that never
    becomes healthy within ``readiness_timeout``
    (:class:`~boxman.exceptions.ProvisionError`) or a missing docker/compose
    plugin (:class:`~boxman.exceptions.RuntimeUnavailable`). All other flow
    (including the ``sys.exit()`` calls throughout) lives in :func:`_main`
    and the setup it hands over to, :func:`_run`.

    The virtualbox provider is registered but Phase 1 (config surface only,
    non-functional): an operation asked of it raises a ``BoxmanError`` of its
    own (``VirtualBoxNotImplementedError``), and so ends here like the rest.

    A SIGTERM, SIGHUP or SIGQUIT stops boxman as a Ctrl-C does: the command
    it is running is stopped first, which a signal to boxman's group no
    longer reaches, as the command runs in a session of its own when there
    is no terminal (#294). Either way the KeyboardInterrupt ends boxman by
    SIGINT: exit 130.

    A ``--json`` mode moves the log to stderr (:func:`_main`); it is put
    back when the command ends, for a caller that runs another.
    """
    with interrupt_on_signals(), streams_kept():
        _cli()


def _cli():
    """The body of :func:`main`, with SIGTERM, SIGHUP and SIGQUIT taken as
    a Ctrl-C."""
    try:
        _main()
    except BoxmanError as exc:
        # A viewer command (e.g. ``snapshot log``) raises the boxman logger
        # to CRITICAL+1 to silence INFO spam before the config is loaded; if
        # loading then fails, restore a level that lets this error through so
        # it is not swallowed (exit 2 with empty output).
        logging.getLogger('boxman').setLevel(logging.ERROR)
        log.error(str(exc))
        sys.exit(2)
    finally:
        # `import-image` downloads a remote manifest to learn its provider,
        # into a directory of its own. The import is over, however the
        # command ended.
        ImageImporter.remove_downloaded_manifest()


def _main():

    arg_parser = parse_args()
    args, remaining = arg_parser.parse_known_args()

    # parse_known_args may leave '--' and trailing positional args in
    # *remaining* when unknown flags appear before '--'.  Split them
    # back out so that extra_args is filled correctly.
    if "--" in remaining:
        sep_idx = remaining.index("--")
        extra_after = remaining[sep_idx + 1:]
        remaining = remaining[:sep_idx]
        if hasattr(args, "extra_args"):
            args.extra_args = (args.extra_args or []) + extra_after

    # Only the 'run' subcommand accepts dynamic task flags;
    # all other subcommands should reject unknown arguments.
    if remaining and (
        getattr(args, 'handler', None) != 'run_task'
    ):
        arg_parser.error(f"unrecognized arguments: {' '.join(remaining)}")

    args.remaining_args = remaining

    # Verbosity: minimal (STATUS) by default; -v/-vv/-vvv (either position)
    # reveal more, -q/--quiet shows warnings+errors only. This overrides the
    # import-time default in loggers/logger.py.
    _verbosity = 0
    if getattr(args, 'quiet', 0):
        set_quiet()
    else:
        _verbosity = resolve_verbosity(args)
        set_verbosity(_verbosity)

    # The logger colours a level (ERROR:, WARNING:) only where it writes to
    # a terminal, as `list` colours its rows; `list --color` sets both.
    set_color(getattr(args, 'color', 'auto'))

    if args.version:
        print(f'v{boxman.metadata.version}')
        sys.exit(0)

    if not hasattr(args, 'handler'):
        arg_parser.print_help()
        sys.exit(1)

    # Defensive allowlist: the parser only ever sets these names, but
    # dispatch resolves them with getattr — reject anything unexpected
    # instead of risking an attribute lookup on the manager.
    if args.handler not in _CLI_HANDLERS:
        arg_parser.error(f"unknown command handler: {args.handler}")

    # 'snapshot log' is a viewer command — suppress INFO logging across the
    # whole run so only the rendered tree (or JSON) reaches the user. virsh
    # execute spam from per-VM snapshot-dumpxml/info/current calls would
    # otherwise drown the few lines of actual output.
    if args.handler == 'snapshot_log':
        logging.getLogger('boxman').setLevel(logging.CRITICAL + 1)

    # A --json mode prints one JSON document on stdout for a program to read
    # (`boxman list --json | jq`), and the logger writes to stdout too: from
    # here to the end of the command, the error main() reports included, it
    # writes to stderr instead. 'ps --json' logs nothing at all, from the
    # first step of its setup to the end of the listing. 'snapshot log'
    # keeps its flag under another name.
    as_json = getattr(args, 'json', False) or getattr(args, 'as_json', False)
    if as_json:
        to_stderr()
    quiet = (suppressed() if args.handler == 'ps' and as_json
             else contextlib.nullcontext())
    with quiet:
        _run(args, _verbosity)


def _run(args, verbosity: int) -> None:
    """
    Give ``args.handler`` what its row of :data:`VERBS` says it needs, one
    level after another, and call it.

    A step that cannot be taken ends the command: it raises a
    :class:`~boxman.exceptions.BoxmanError`, which :func:`main` reports.
    None logs its reason and exits where it is met: ``snapshot log``
    silences the log for its whole run, and only :func:`main` lets the
    error through again.

    After a handler that is given no sessions the command ends here, with
    ``SystemExit(0)``. A handler given sessions returns, and :func:`main`
    with it.

    Args:
        args: The parsed command line.
        verbosity: How many ``-v`` it carries.
    """
    verb = VERBS[args.handler]

    # PROJECT. The project config is read before the app config, so a
    # command that has no project to work on ends before boxman.yml is
    # looked for, or created.
    conf = _project_conf(args, verb)
    manager = BoxmanManager(config=conf)
    if conf is not None and manager.config.get('project') in (None, ''):
        # The name of every VM, network and cache entry of the project
        # starts with it. Without one the verbs ended in a KeyError
        # traceback, or named them for None; an empty file, [] or {} was
        # "no project config found", exit 1, on five of them.
        raise ConfigError(
            f"{os.path.abspath(conf)} names no project: add a line "
            f"'project: <name>'")

    # APP: the same load/merge/inject path for every verb, so that a viewer
    # honors boxman.yml (uri, sudo lists) and the resolved runtime as the
    # working verbs do.
    boxman_config = None
    extra = {}
    make_default = False
    if verb.needs >= Needs.APP:
        _refuse_a_runtime_with_no_project(args, verb, conf)
        # Nothing at the default location is the default config, which is
        # written once the steps below have refused what they refuse.
        boxman_config, make_default = read_boxman_config(args.boxman_conf)
        if verb.needs >= Needs.READY and verbosity >= 3:
            _echo_provider_commands(boxman_config)
        # make the app-level (boxman.yml) available to the manager
        manager.load_app_config(boxman_config)
        manager.runtime = _runtime_name(args, verb, conf, boxman_config)
        if verb.extra is not None:
            extra = verb.extra(manager, boxman_config)

    if verb.needs >= Needs.READY:
        _bind_runtime(manager, args, verb)
    elif verb.needs >= Needs.RUNTIME and conf is not None:
        # RUNTIME: scope the runtime to this project, as the working verbs
        # do, so a viewer targets the right container. Without a project
        # there is none: the handler asks this host's libvirt.
        manager.runtime_instance.bind_project(args.conf, manager.config)

    if verb.needs >= Needs.SESSIONS:
        # Before the runtime is given the workdirs or started: a provider
        # that does not run under it (the docker-compose provider and
        # virtualbox need 'local'), one boxman does not know and a session
        # that refuses its config are refused before anything is made or
        # started there. A ConfigError, which main() says.
        provider_types = verb.providers(manager, args, boxman_config)
        for provider_type in provider_types:
            ensure_provider_runs_under(provider_type, manager.runtime)
        _build_sessions(manager, boxman_config, provider_types)

    if verb.capability is not None:
        # the providers' specs and the arguments decide: before the start
        _refuse_what_no_cluster_can_do(manager, args, verb.capability)

    if verb.precheck is not None:
        # the handler's own refusals of the config and the arguments: under
        # the docker runtime they came once the container was started
        verb.precheck(manager, args)

    # Nothing the config alone refuses is left: the command goes on.
    if make_default:
        make_default_boxman_config()

    if verb.needs >= Needs.READY:
        _start_runtime(manager, verb)

    if verb.uses_workspace_files and manager.config:
        # nothing refused it: a project an earlier boxman laid out
        # elsewhere gets its key pair and compose files where this one looks
        manager.adopt_files_left_by_split()

    getattr(manager, args.handler)(args, **extra)

    if verb.needs < Needs.SESSIONS:
        # As each of these handlers' own branches always ended. A shell sees
        # status 0 either way; a caller that runs main() in-process sees a
        # SystemExit here and a plain return from a handler given sessions.
        sys.exit(0)


def _project_conf(args, verb: Verb) -> str | None:
    """The ``conf.yml`` the handler's manager is built from, or None when it
    works without a project."""
    if verb.needs < Needs.PROJECT or verb.project == 'none':
        return None
    if verb.project == 'optional' and not os.path.isfile(args.conf):
        return None
    return args.conf


def _echo_provider_commands(boxman_config: dict) -> None:
    """-vvv: echo the underlying shell commands (provider 'verbose' flag)."""
    _providers = boxman_config.setdefault('providers', {})
    for _pname, _pcfg in list(_providers.items()):
        if isinstance(_pcfg, dict):
            _pcfg['verbose'] = True


def _refuse_a_runtime_with_no_project(args, verb: Verb, conf: str | None) -> None:
    """
    A handler that works with or without a project, run without one, asks
    boxman.yml's libvirt provider on the local runtime; under the docker
    runtime libvirt is a project's container, so it needs that project's
    conf.yml (#277). Only the command line names another runtime for it,
    so this is decided before boxman.yml is read, or made.

    Raises:
        ConfigError: The conf.yml that is not there is the error, as it is
            for every verb that needs one (load_config): no runtime is
            unreachable and no provider lacks a capability.
    """
    if (verb.project == 'optional' and conf is None
            and args.runtime not in (None, 'local')):
        raise ConfigError(
            f"no project config found ({args.conf}): under the "
            f"'{args.runtime}' runtime libvirt runs in a project's "
            f"container, so run this beside that project's conf.yml")


def _runtime_name(args, verb: Verb, conf: str | None, boxman_config: dict) -> str:
    """The runtime's name as it was given: the CLI flag overrides
    boxman.yml's default. A handler run without the project it may have
    is on the local runtime (:func:`_refuse_a_runtime_with_no_project`)."""
    if verb.project == 'optional' and conf is None:
        return 'local'
    return args.runtime or boxman_config.get('runtime', DEFAULT_RUNTIME)


def _bind_runtime(manager: BoxmanManager, args, verb: Verb) -> None:
    """READY, its first half: a workdir another runtime used is asked
    about, and the runtime is bound to the project, for a handler that works
    in it. Nothing is made, written or started."""
    # If any workdir on disk was previously owned by a different
    # runtime, prompt the user to switch to a runtime-specific path
    # before we lock it into the bind-mount list.
    if 'reconcile' not in verb.skip:
        manager.reconcile_workdirs_with_runtime(
            manager.runtime_instance.name)

    # Tell the runtime which project it serves. The docker runtime takes
    # where the project conf.yml lives, so bundled assets are deployed
    # next to it (in .boxman/runtime/docker/), and the project name, so
    # Docker resources (container, volumes, network) are scoped per
    # project. The local runtime has nothing to scope.
    #
    # --force on provision/up already means "deprovision what is
    # there first", so it is also the authorisation to recreate the
    # runtime container while guests are running inside it
    # (#164 FB-2). Verbs without --force refuse instead: the fix
    # for `boxman ps` hitting a recreate is not to kill a guest.
    #
    # Restricted to those two handlers by name. `force` is a dest
    # several unrelated subcommands share — `snapshot take
    # --overwrite` and `create-templates --force` set it too — and
    # neither of those asks to destroy a running guest, so reading
    # the flag alone would let a snapshot overwrite authorise it
    # (#164 FB-2 review).
    manager.runtime_instance.bind_project(
        args.conf, manager.config,
        allow_recreate=(args.handler in FORCE_AUTHORISES_RECREATE
                        and bool(getattr(args, 'force', False))))


def _start_runtime(manager: BoxmanManager, verb: Verb) -> None:
    """READY, its second half, once what the config alone can refuse has
    been: the workdirs brought to where commands run, and the runtime
    started."""
    runtime_instance = manager.runtime_instance
    if not runtime_instance.shares_host_filesystem:
        # Collect every workdir from the project config (clusters and
        # templates) and pass them to the runtime so they can be
        # bind-mounted into the container. Template workdirs must be
        # included — otherwise qemu-img/rsync inside the container can
        # not see files copied to the host-side template directory.
        workdirs = manager.collect_workdirs()
        if workdirs:
            runtime_instance.workdirs = workdirs
            manager.prepare_runtime_workdirs(workdirs)

    if 'ensure_ready' not in verb.skip:
        # ensure the runtime environment is up and ready before proceeding
        runtime_instance.ensure_ready()


def _clusters_the_arguments_select(manager: BoxmanManager, args) -> list[str] | None:
    """
    The clusters a sub-command's arguments select, for
    :func:`_refuse_what_no_cluster_can_do`.

    ``--cluster`` selects the one it names; ``--vm``, one domain
    (``pxe-boot``), selects the cluster the config has it in, or for a
    domain the config does not have the VM clusters, whose session it is
    reached with (``session_for_vm``); otherwise every cluster of the
    project is selected. ``--vms`` does not change which clusters are.

    Returns:
        Cluster names, or None for a ``--cluster`` the project does not
        have, which is the handler's to refuse.
    """
    clusters = list((manager.config or {}).get('clusters') or {})
    named = getattr(args, 'cluster', None)
    if named is not None:
        return [named] if named in clusters else None
    domain = getattr(args, 'vm', None)
    if domain:
        owner = manager._vm_cluster_map().get(domain)
        if owner is not None:
            return [owner]
        return list(manager._vm_clusters) or clusters
    return clusters


def _refuse_what_no_cluster_can_do(manager: BoxmanManager, args,
                                   capability: str) -> None:
    """
    End a sub-command that needs *capability* when the provider of no
    selected cluster has it; otherwise leave out each selected cluster
    whose provider lacks it, with one warning, and let the handler act on
    the rest.

    A fact of each cluster's provider decides
    (:attr:`boxman.providers.ProviderSpec.capabilities`), not the sessions
    that were built: a project of docker-compose clusters with no
    ``provider:`` section has a libvirt session as well. Which clusters
    are selected is :func:`_clusters_the_arguments_select`.

    A cluster left out (``BoxmanManager.leave_out``) is out of the
    handler's work on VMs: ``_select_vm_targets`` and ``_vm_clusters`` do
    not hand it on, and ``update`` neither adds nor changes its VMs. A
    docker-compose cluster is selected for its own verbs through
    ``_select_dc_clusters``, which a capability it has leaves alone.

    ``--vms`` names VMs to act on: when every VM it names is in a cluster
    left out, nothing would be acted on, and that ends the sub-command
    too, naming those clusters.

    Raises:
        CapabilityError: No selected cluster has it, or none of the VMs
            ``--vms`` names is in one that has.
    """
    selected = _clusters_the_arguments_select(manager, args)
    if selected is None:
        return
    provider = {name: manager.provider_type_for_cluster(name)
                for name in selected}
    without = [name for name in selected
               if not manager.cluster_can(name, capability)]
    # the sub-command as it was typed: ``storage df``
    typed = ' '.join(word for word in (
        args.command, getattr(args, 'subcommand', None)) if word)

    def refuse(names) -> None:
        raise CapabilityError(
            f"'{typed}' needs {capability}, which no selected cluster has "
            f"({', '.join(f'{n}: {provider[n]}' for n in names)})")

    if selected and len(without) == len(selected):
        refuse(selected)
    vms = getattr(args, 'vms', None)
    if without and vms is not None and str(vms).strip().lower() != 'all':
        named_in = list(dict.fromkeys(
            cluster for _vm, cluster, *_ in manager._select_vm_targets(args)))
        if named_in and all(name in without for name in named_in):
            refuse(named_in)
    for name in without:
        log.warning(f"'{typed}' needs {capability}, which {name} "
                    f"({provider[name]}) does not have: skipped")
    manager.leave_out(without)


def _build_sessions(manager: BoxmanManager, boxman_config: dict,
                    provider_types: list[str]) -> None:
    """SESSIONS: build a session for each of *provider_types* via the
    registry, and register it with the manager. Each runs under the
    runtime: :func:`_run` has refused one that does not. Building one makes
    nothing and runs nothing, so the runtime is bound and not yet started:
    the container it injects is the project's."""
    for _ptype in provider_types:
        # Enrich the project config with runtime-aware provider
        # settings — for EVERY provider type, so app-level
        # (boxman.yml) settings serve as DEFAULTS and project-level
        # (conf.yml) settings always take precedence. The provider
        # block is built unconditionally so a project without a
        # ``provider:`` section (defaulted to libvirt by
        # primary_provider_type) still inherits the runtime URI/sudo
        # defaults instead of silently falling back to a local
        # qemu:///system.
        enriched_config = manager.config.copy()
        existing_provider = enriched_config.get('provider') or {}
        merged_provider = effective_provider_config(
            _ptype, boxman_config.get('providers', {}),
            # a block the project leaves empty is taken for an empty one
            {_ptype: (existing_provider.get(_ptype) or {}).copy()},
            manager.get_provider_config_with_runtime)
        enriched_config['provider'] = {
            **existing_provider,
            _ptype: merged_provider,
        }
        session_config = enriched_config

        try:
            session = create_session(_ptype, session_config)
        except ValueError as exc:
            # a provider the registry does not know, named with the ones
            # it does: the project config names it
            raise ConfigError(str(exc)) from exc
        session.project_context = manager.project_context()
        # before any command runs: a bad guest_clock_wait met after a
        # revert could only be ignored (#275). Every session has the
        # check; one with nothing to check does nothing. A ConfigError
        # here is main()'s clean exit 2.
        session.validate_provider_config()
        manager.register_session(_ptype, session)


if __name__ == '__main__':
    main()
