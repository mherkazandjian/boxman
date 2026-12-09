#!/usr/bin/env python

import logging
import os
import sys

import jinja2
import yaml

import boxman
from boxman import log
from boxman.exceptions import BoxmanError, ConfigError
from boxman.loggers.logger import set_quiet, set_verbosity, suppressed
from boxman.manager import BoxmanManager
from boxman.providers import (
    PROVIDERS,
    create_session,
    merge_provider_configs,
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

#: Names of the :class:`BoxmanManager` methods the CLI may dispatch to.
#: The parser declares them via ``set_defaults(handler='<name>')`` and
#: :func:`_main` resolves the bound method with ``getattr`` at dispatch
#: time, so decorating or aliasing a handler method can never silently
#: break dispatch (the old ``args.func is BoxmanManager.x`` identity
#: comparisons did).
_CLI_HANDLERS = frozenset({
    'import_image', 'push_image', 'inspect_image', 'create_templates',
    'list_projects', 'provision', 'up', 'update', 'down',
    'destroy_runtime', 'destroy', 'deprovision', 'snapshot_take',
    'snapshot_list', 'snapshot_log', 'snapshot_restore', 'snapshot_delete',
    'snapshot_collapse', 'snapshot_prune', 'storage_df', 'storage_trim', 'storage_compact',
    'storage_optimize', 'storage_compress_snapshots', 'storage_pools',
    'suspend_vm',
    'resume_vm', 'save_vm', 'start_vm', 'finish_install', 'run_task', 'ps',
    'show_conf',
    'ssh_session', 'exec_container', 'pxe_boot', 'netlab_deploy',
    'netlab_destroy', 'netlab_inspect', 'netlab_ssh',
})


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
    tools, ``verbose: False``, ``use_sudo: False``).

    For any other path a :class:`FileNotFoundError` is raised when the
    file is missing.

    :param path: The path to the configuration file
    :return: The configuration dictionary
    """
    expanded = os.path.expanduser(path)
    default_path = os.path.expanduser("~/.config/boxman/boxman.yml")

    if not os.path.isfile(expanded):
        # Only auto-create when using the default location
        if os.path.abspath(expanded) == os.path.abspath(default_path):
            os.makedirs(os.path.dirname(default_path), exist_ok=True)
            config = _default_boxman_config()
            with open(default_path, "w") as fobj:
                yaml.dump(config, fobj, default_flow_style=False)
            log.info(
                f"created default boxman config at {default_path}"
            )
            return config
        else:
            raise FileNotFoundError(
                f"boxman config not found: {expanded}"
            )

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

    try:
        config = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:
        raise yaml_config_error(exc, expanded) from exc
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
    (including the ``sys.exit()`` calls throughout) lives in :func:`_main`.

    The virtualbox provider is registered but Phase 1 (config surface only,
    non-functional): an operation asked of it raises a ``BoxmanError`` of its
    own (``VirtualBoxNotImplementedError``), and so ends here like the rest.

    A SIGTERM, SIGHUP or SIGQUIT stops boxman as a Ctrl-C does: the command
    it is running is stopped first, which a signal to boxman's group no
    longer reaches, as the command runs in a session of its own when there
    is no terminal (#294). Either way the KeyboardInterrupt ends boxman by
    SIGINT: exit 130.
    """
    with interrupt_on_signals():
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

    if args.handler == 'list_projects':
        manager = BoxmanManager(config=None)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # Handle 'image push' — provider-agnostic; no project config needed.
    if args.handler == 'push_image':
        manager = BoxmanManager(config=None)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # Handle 'image inspect' — provider-agnostic; no project config needed.
    if args.handler == 'inspect_image':
        manager = BoxmanManager(config=None)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # Handle 'ps' — needs config and virsh but not a full provider session
    if args.handler == 'ps':
        import contextlib
        _ps_json = getattr(args, 'json', False)
        _cm = suppressed() if _ps_json else contextlib.nullcontext()
        with _cm:
            manager = BoxmanManager(config=args.conf)
            if not manager.config:
                log.error("no project config found (conf.yml)")
                sys.exit(1)
            # same load/merge/inject path as the other verbs so ps honors
            # boxman.yml (uri, sudo lists) and the resolved runtime
            boxman_config = load_boxman_config(os.path.expanduser(args.boxman_conf))
            manager.load_app_config(boxman_config)
            manager.runtime = args.runtime or boxman_config.get('runtime', DEFAULT_RUNTIME)
            # scope the runtime to this project (as the full session path
            # does) so ps targets the right container
            manager.runtime_instance.bind_project(args.conf, manager.config)
            getattr(manager, args.handler)(args)
        sys.exit(0)

    # 'storage pools' — libvirt's storage pools, with or without a project
    # (#277). Without a conf.yml it asks boxman.yml's libvirt provider on the
    # local runtime; under the docker runtime libvirt is a project's
    # container, so it needs that project's conf.yml.
    if args.handler == 'storage_pools':
        conf = args.conf if os.path.isfile(args.conf) else None
        manager = BoxmanManager(config=conf)
        boxman_config = load_boxman_config(os.path.expanduser(args.boxman_conf))
        manager.load_app_config(boxman_config)
        if conf is None:
            if args.runtime not in (None, 'local'):
                log.error(
                    f"no project config found ({args.conf}): under the "
                    f"'{args.runtime}' runtime libvirt runs in a project's "
                    f"container, so run this beside that project's conf.yml")
                sys.exit(2)
            manager.runtime = 'local'
        else:
            manager.runtime = args.runtime or boxman_config.get('runtime', DEFAULT_RUNTIME)
            manager.runtime_instance.bind_project(args.conf, manager.config)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # 'snapshot log' is a viewer command — suppress INFO logging across the
    # whole run so only the rendered tree (or JSON) reaches the user. virsh
    # execute spam from per-VM snapshot-dumpxml/info/current calls would
    # otherwise drown the few lines of actual output. The dispatch then
    # falls through to the regular provider-setup path below.
    if args.handler == 'snapshot_log':
        logging.getLogger('boxman').setLevel(logging.CRITICAL + 1)

    # Handle 'conf' — show effective merged configuration
    if args.handler == 'show_conf':
        manager = BoxmanManager(config=args.conf)
        if not manager.config:
            log.error("no project config found (conf.yml)")
            sys.exit(1)
        boxman_config = load_boxman_config(os.path.expanduser(args.boxman_conf))
        manager.load_app_config(boxman_config)
        runtime = args.runtime or boxman_config.get('runtime', DEFAULT_RUNTIME)
        manager.runtime = runtime
        # Compute merged provider config (same logic as provision path)
        provider_type = primary_provider_type(manager.config)
        provider_conf_with_runtime = manager.get_provider_config_with_runtime(
            boxman_config.get('providers', {}).get(provider_type, {})
        )
        project_provider = manager.config.get('provider', {}).get(provider_type, {})
        merged_provider = merge_provider_configs(
            provider_conf_with_runtime, project_provider)
        getattr(manager, args.handler)(args, merged_provider=merged_provider)
        sys.exit(0)

    # Handle 'run' — needs config but not a provider session or runtime
    if args.handler == 'run_task':
        manager = BoxmanManager(config=args.conf)
        if not manager.config:
            log.error("no project config found (conf.yml)")
            sys.exit(1)
        if not manager.config.get("tasks") and not getattr(args, "cmd", None):
            if not getattr(args, "list_tasks", False):
                log.error(
                    "no 'tasks' section found in conf.yml. "
                    "Define tasks or use --cmd for ad-hoc commands."
                )
                sys.exit(1)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # Handle 'ssh' — needs config but not a provider session or runtime
    if args.handler == 'ssh_session':
        manager = BoxmanManager(config=args.conf)
        if not manager.config:
            log.error("no project config found (conf.yml)")
            sys.exit(1)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    # Handle 'exec' — container access; needs config but not the full libvirt
    # provider setup (the dc session is created on demand via _dc_session).
    if args.handler == 'exec_container':
        manager = BoxmanManager(config=args.conf)
        if not manager.config:
            log.error("no project config found (conf.yml)")
            sys.exit(1)
        getattr(manager, args.handler)(args)
        sys.exit(0)

    else:
        # use the config of a deployment specified on the cmd line only if
        # not importing an image
        config = None if args.handler == 'import_image' else args.conf
        manager = BoxmanManager(config=config)

        # load the boxman app configuration
        boxman_config = load_boxman_config(os.path.expanduser(args.boxman_conf))

        # -vvv: echo the underlying shell commands (provider 'verbose' flag).
        if _verbosity >= 3:
            _providers = boxman_config.setdefault('providers', {})
            for _pname, _pcfg in list(_providers.items()):
                if isinstance(_pcfg, dict):
                    _pcfg['verbose'] = True

        # make the app-level (boxman.yml) available to the manager
        manager.load_app_config(boxman_config)

        # resolve the runtime: CLI flag overrides boxman.yml default
        runtime = args.runtime or boxman_config.get('runtime', DEFAULT_RUNTIME)
        manager.runtime = runtime

        # If any workdir on disk was previously owned by a different
        # runtime, prompt the user to switch to a runtime-specific path
        # before we lock it into the bind-mount list. Skip for destroy
        # (we're about to nuke the workdir anyway — prompting would be
        # absurd, especially with -y).
        if args.handler != 'destroy':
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
        runtime_instance = manager.runtime_instance
        runtime_instance.bind_project(
            args.conf, manager.config,
            allow_recreate=(args.handler in FORCE_AUTHORISES_RECREATE
                            and bool(getattr(args, 'force', False))))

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

        # Handle destroy-runtime — tear down Docker resources without
        # starting the container first
        if args.handler == 'destroy_runtime':
            getattr(manager, args.handler)(args)
            sys.exit(0)

        # Commands that manage the runtime themselves (they start it
        # best-effort rather than hard-requiring it, so they still work
        # when the runtime is broken or unreachable).
        manages_own_runtime = args.handler == 'destroy'

        if not manages_own_runtime:
            # ensure the runtime environment is up and ready before proceeding
            manager.runtime_instance.ensure_ready()

        # Handle create-templates — it doesn't need a full provider session
        if args.handler == 'create_templates':
            getattr(manager, args.handler)(args)
            sys.exit(0)

        if args.handler == 'import_image':

            # if the provider is specified in the cmd line, use it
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
                    log.error(str(exc))
                    sys.exit(2)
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
        else:
            provider_type = primary_provider_type(manager.config)

        # Build a session for every provider declared in the project config
        # via the registry (import-image keeps its single-provider flow —
        # the provider type comes from the manifest / CLI flag above).
        if args.handler == 'import_image':
            provider_types = [provider_type]
        else:
            provider_types = (
                list(manager.config.get('provider', {}).keys()) or [provider_type]
            )
            # Also cover any cluster-level ``provider:`` override so a mixed
            # config fails fast with the friendly registry error (exit 2)
            # instead of a mid-provision traceback when a cluster resolves
            # to a provider no session was built for.
            for _cluster_name in (manager.config.get('clusters') or {}):
                _cluster_type = manager.provider_type_for_cluster(_cluster_name)
                if _cluster_type not in provider_types:
                    provider_types.append(_cluster_type)

        for _ptype in provider_types:
            # A provider that does not run under the resolved runtime (the
            # docker-compose provider and virtualbox need 'local') is refused
            # before its session is built. Fail fast with a clean message.
            try:
                ensure_provider_runs_under(_ptype, manager.runtime)
            except ConfigError as exc:
                log.error(str(exc))
                sys.exit(2)
            # merge runtime metadata into the provider config from boxman.yml
            provider_conf_with_runtime = manager.get_provider_config_with_runtime(
                boxman_config.get('providers', {}).get(_ptype, {})
            )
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
            project_provider = (existing_provider.get(_ptype) or {}).copy()
            # Start from app-level defaults, then overlay project-level on
            # top via the shared sudo-list-aware merge
            merged_provider = merge_provider_configs(
                provider_conf_with_runtime, project_provider)
            enriched_config['provider'] = {
                **existing_provider,
                _ptype: merged_provider,
            }
            session_config = enriched_config

            try:
                session = create_session(_ptype, session_config)
            except (NotImplementedError, ValueError) as exc:
                log.error(str(exc))
                sys.exit(2)
            session.manager = manager
            # before any command runs: a bad guest_clock_wait met after a
            # revert could only be ignored (#275). A ConfigError here is
            # main()'s clean exit 2.
            if hasattr(session, 'validate_guest_clock_wait'):
                session.validate_guest_clock_wait()
            manager.register_session(_ptype, session)

        getattr(manager, args.handler)(args)


if __name__ == '__main__':
    main()
