import os
import signal
import sys
from multiprocessing import Process, Queue
from typing import Any, Optional

from boxman import log
from boxman.abstract.providers import ProviderSession
from boxman.config_cache import BoxmanCache
from boxman.manager_parts.compose import ComposeMixin
from boxman.manager_parts.config import ConfigMixin
from boxman.manager_parts.control import ControlMixin
from boxman.manager_parts.flows import FlowsMixin
from boxman.manager_parts.guest_os import GuestOSMixin
from boxman.manager_parts.hooks import HooksMixin
from boxman.manager_parts.images import ImagesMixin
from boxman.manager_parts.misc import MiscMixin
from boxman.manager_parts.naming import NamingMixin
from boxman.manager_parts.netlab import NetlabMixin
from boxman.manager_parts.networks import NetworksMixin
from boxman.manager_parts.snapshot_prune import SnapshotPruneMixin
from boxman.manager_parts.snapshots import SnapshotsMixin
from boxman.manager_parts.ssh import SSHMixin
from boxman.manager_parts.storage_pools import StoragePoolsMixin
from boxman.manager_parts.vms import VMsMixin
from boxman.manager_parts.workspace import WorkspaceMixin
from boxman.netlab import ContainerlabManager
from boxman.project_context import ProjectContext
from boxman.providers import (
    create_session,
    effective_provider_config,
    merge_provider_configs,
    primary_provider_type,
    provider_spec,
)
from boxman.providers.libvirt.commands import VirshCommand
from boxman.runtime import RuntimeBase, create_runtime
from boxman.utils.jinja_env import create_jinja_env
from boxman.utils.shell import interrupt_on_signals, stop_workers

#: Seconds to wait for a finished child's queue message before declaring its
#: result missing (the child has already joined, so any wait here is just
#: feeder-thread flush latency — or a child that died before queue.put).
_PARALLEL_RESULT_TIMEOUT = 5
_PARALLEL_POLL_INTERVAL = 0.2
# how long an abandoned worker gets to exit after SIGTERM before SIGKILL,
# beyond the time the stop of the command it runs may take
_PARALLEL_STOP_TIMEOUT = 5
# _abandon_parallel could not change SIGINT (not on the main thread)
_NOT_IGNORED = object()


def _parallel_worker(result_queue, label, target, args):
    """
    Child-process wrapper for :meth:`BoxmanManager._run_parallel`.

    Always reports the outcome on *result_queue* — even when *target*
    raises — so the parent can never mistake a crashed worker for a
    success (or block forever waiting for a message that never comes).

    *target* runs with :func:`~boxman.utils.shell.interrupt_on_signals`:
    the SIGTERM the parent stops it with, when interrupted itself, stops the
    command it is running as a Ctrl-C does, rather than end the worker
    there and then and leave the command running on alone (#294); so does a
    SIGHUP or SIGQUIT. Python handlers, not ignored signals, so the commands
    it starts take SIGINT as boxman does. Stopped, the worker has no result,
    and exits 130.

    Once *target* has returned, the parent owns cancellation: SIGINT is
    ignored while the result is written and flushed. A terminal's Ctrl-C
    reaches every process in its group, and one landing mid-write would
    leave half a message in the pipe, which the parent's drain would then
    wait on forever. A SIGTERM ends the worker there, with no command left
    to stop.
    """
    with interrupt_on_signals(worker=True):
        try:
            outcome = (label, True, target(*args))
        except Exception as exc:
            outcome = (label, False, f"{type(exc).__name__}: {exc}")
        except KeyboardInterrupt:
            sys.exit(128 + signal.SIGINT)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    result_queue.put(outcome)


class BoxmanManager(
    ConfigMixin, WorkspaceMixin, NamingMixin, SSHMixin,
    ImagesMixin, NetworksMixin, VMsMixin,
    SnapshotsMixin, FlowsMixin, ComposeMixin, ControlMixin, NetlabMixin,
    MiscMixin, GuestOSMixin, StoragePoolsMixin, SnapshotPruneMixin, HooksMixin,
):
    def __init__(self,
                 config: dict[str, Any] | None = None):
        """
        Initialize the BoxmanManager.

        Args:
            config: Optional configuration dictionary or path to config file
        """
        #: Optional[str]: the path to the configuration file if one was provided
        self.config_path: str | None = None

        #: Optional[Dict[str, Any]]: the loaded configuration dictionary
        self.config: dict[str, Any] | None = None

        #: Optional[str]: the rendered project config as text, kept from
        #: :meth:`load_config` so ``boxman conf`` can show it without
        #: depending on the best-effort ``*.rendered.yml`` dump.
        self.rendered_config_text: str | None = None

        #: the private backing field for the provider property (the
        #: default session — see :meth:`register_session`)
        self._provider = None

        #: Dict[str, ProviderSession]: live sessions keyed by provider
        #: type ('libvirt', 'virtualbox', …); populated by
        #: :meth:`register_session` and consumed by
        #: :meth:`session_for_cluster`.
        #:
        #: .. note:: Keying by provider *type* is correct for Phase 1:
        #:    a libvirt host has one connection, so two libvirt clusters
        #:    share one session. The per-cluster session model ADR-001
        #:    needs (one docker-compose *project* per cluster) re-keys
        #:    this map by cluster in Phase 3 (#51); the
        #:    :meth:`session_for_cluster` / :meth:`session_for_vm` seam
        #:    keeps every call site unchanged when that lands.
        self._sessions: dict[str, ProviderSession] = {}

        #: the logger instance
        self.logger = log

        #: str: the runtime environment name ('local', 'docker-compose', etc.)
        self._runtime_name: str = 'local'

        #: Optional[RuntimeBase]: the resolved runtime instance (created lazily)
        self._runtime_instance: RuntimeBase | None = None

        #: Optional[ContainerlabManager]: created lazily when conf.yml has a
        #: ``containerlab:`` block (see :meth:`netlab`).
        self._netlab: ContainerlabManager | None = None

        if isinstance(config, str):
            self.config_path = config
            self.config = self.load_config(config)
            self.resolve_workspace_defaults()

        self.cache = BoxmanCache()

        #: Optional[Dict[str, Any]]: the boxman application-level config (from boxman.yml)
        self.app_config: dict[str, Any] | None = None

    @property
    def provider(self) -> Optional["ProviderSession"]:
        """
        Get the default provider session (compat shim).

        Cluster-scoped flows should use :meth:`session_for_cluster`
        instead; this property remains for call sites that are
        provider-type specific (import-image, template management) or
        genuinely single-session.

        Returns:
            The provider session instance or None if not initialized.
            Any provider that satisfies the ``ProviderSession`` protocol
            (``LibVirtSession``, ``VirtualBoxSession``, ...) is accepted.
        """
        return self._provider

    @provider.setter
    def provider(self, value: "ProviderSession") -> None:
        """
        Set the default provider session (compat shim).

        Prefer :meth:`register_session`. The setter keeps older call
        sites and tests working: the assigned session is also registered
        under the project's primary provider type so that
        :meth:`session_for_cluster` resolves it.

        Args:
            value: The provider session instance
        """
        self._provider = value
        if value is not None:
            # ``getattr`` keeps the setter safe on ``__new__``-built
            # managers (used in tests), which have no ``config`` yet.
            self._get_sessions()[
                primary_provider_type(getattr(self, 'config', None))
            ] = value

    def _get_sessions(self) -> dict[str, "ProviderSession"]:
        """
        Return the provider-type → session map, creating it if needed.

        Managers are sometimes constructed with ``__new__`` in tests
        (bypassing ``__init__``); the lazy guard keeps the session map
        available on those instances too.
        """
        if not hasattr(self, '_sessions'):
            self._sessions = {}
        return self._sessions

    def _update_sessions_with_runtime(self) -> None:
        """
        Ensure every registered session's provider config carries the
        runtime metadata (``runtime``, ``runtime_container``) so provider
        commands are wrapped for the active runtime.

        Call this at the start of every verb flow that drives provider
        commands; without it a session built before the runtime was
        resolved would run virsh on the local host instead of inside the
        runtime container.
        """
        # every session has it (SessionConfigMixin); one with no runtime
        # metadata to take does nothing
        for _session in self._get_sessions().values():
            _session.update_provider_config_with_runtime()

    def register_session(self, provider_type: str, session: "ProviderSession") -> None:
        """
        Register a live *session* for *provider_type*.

        The first registered session also becomes the default session
        returned by the legacy :attr:`provider` property.

        Args:
            provider_type: The provider type name (e.g. ``libvirt``).
            session: The constructed provider session.
        """
        self._get_sessions()[provider_type] = session
        if getattr(self, '_provider', None) is None:
            self._provider = session

    def provider_type_for_cluster(self, cluster_name: str) -> str:
        """
        Resolve the provider type that manages *cluster_name*.

        A per-cluster ``provider:`` key wins (config schema v2.0 makes
        this official in Phase 2 of the docker-compose provider epic);
        otherwise the project's primary provider type applies.

        Args:
            cluster_name: The cluster name as it appears under
                ``clusters:`` in the project config.

        Returns:
            The provider type name.
        """
        cluster = ((self.config or {}).get('clusters') or {}).get(cluster_name) or {}
        return cluster.get('provider') or primary_provider_type(self.config)

    def cluster_can(self, cluster_name: str, capability: str) -> bool:
        """
        Whether the provider of *cluster_name* has *capability*
        (:attr:`boxman.providers.ProviderSpec.capabilities`).

        What a loop over the clusters asks before it hands one to a
        session method that only some providers have. A fact of the
        provider's spec, not of the session that was built: never probe
        a session with ``hasattr`` for it.

        Args:
            cluster_name: The cluster name as it appears under
                ``clusters:`` in the project config.
            capability: One of :data:`boxman.providers.CAPABILITIES`.
        """
        spec = provider_spec(self.provider_type_for_cluster(cluster_name))
        return spec is not None and capability in spec.capabilities

    def _vm_can(self, full_vm_name: str, capability: str) -> bool:
        """
        :meth:`cluster_can` for the cluster of *full_vm_name*. A name the
        config does not have is asked of the project's provider.
        """
        return self.cluster_can(
            self._vm_cluster_map().get(full_vm_name), capability)

    def _has_libvirt_clusters(self) -> bool:
        """
        Whether this project has any clusters that resolve to the libvirt
        provider. Projects without a ``provider:`` section default to
        libvirt (see :func:`primary_provider_type`).

        Used to skip libvirt-only virsh probes in projects that have no
        libvirt clusters at all (e.g. a pure docker-compose project).
        """
        config = self.config or {}
        clusters = config.get('clusters') or {}
        if not clusters:
            return False
        if not (config.get('provider') or {}):
            return True
        return any(
            self.provider_type_for_cluster(name) == 'libvirt'
            for name in clusters
        )

    def _libvirt_provider_config(self) -> dict[str, Any]:
        """
        Resolve the libvirt provider config for a one-off virsh probe:
        the project's ``provider.libvirt`` block merged over app-level
        (boxman.yml) ``providers.libvirt`` defaults, with runtime
        metadata injected.
        """
        provider_config = (
            (self.config or {}).get('provider', {}).get('libvirt', {}))
        if self.app_config and 'providers' in self.app_config:
            app_prov = self.app_config['providers'].get('libvirt', {})
            provider_config = merge_provider_configs(app_prov, provider_config)
        if hasattr(self, 'runtime_instance'):
            provider_config = self.runtime_instance.inject_into_provider_config(
                provider_config)
        return provider_config

    def _libvirt_session_over(self, provider_config: dict[str, Any]
                              ) -> "ProviderSession":
        """
        A libvirt session over *provider_config*, the block
        :meth:`_libvirt_provider_config` resolves, for a verb that acts on
        the connection rather than on a cluster: ``create-templates``, which
        builds no sessions, and ``storage pools``, which may have no
        project. Not a cluster's session: a cluster's session lays the
        project's block over the runtime's keys rather than under them.
        """
        session = create_session(
            'libvirt', {**(self.config or {}),
                        'provider': {'libvirt': provider_config}})
        session.project_context = self.project_context()
        return session

    def _virsh(self) -> "VirshCommand":
        """
        Build a one-off VirshCommand for a libvirt probe, using the config
        from :meth:`_libvirt_provider_config` so app-level settings and the
        runtime (local host vs. container) are honored.
        """
        return VirshCommand(provider_config=self._libvirt_provider_config())

    def session_for_cluster(self, cluster_name: str) -> "ProviderSession":
        """
        Return the provider session that manages *cluster_name*.

        Args:
            cluster_name: The cluster name as it appears under
                ``clusters:`` in the project config.

        Returns:
            The provider session registered for the cluster's provider
            type.

        Raises:
            ValueError: If no session is registered for the cluster's
                provider type.
        """
        provider_type = self.provider_type_for_cluster(cluster_name)
        session = self._get_sessions().get(provider_type)
        if session is not None:
            return session
        # Compat parity: when nothing is registered for the project's
        # *primary* type but a default session was assigned directly
        # (older tests / call sites poke ``_provider`` without going
        # through :meth:`register_session`), resolve to it — exactly
        # what the old single ``self.provider`` did for every flow.
        default = getattr(self, '_provider', None)
        if default is not None and provider_type == primary_provider_type(self.config):
            return default
        raise ValueError(
            f"no provider session registered for provider "
            f"'{provider_type}' (needed by cluster '{cluster_name}')"
        )

    def _dc_session(self, cluster_name: str) -> "ProviderSession":
        """Return the docker-compose session for *cluster_name*, lazily creating
        and caching one if none is registered.

        The read-only display/access verbs (``ps``/``connect_info``/``exec``)
        dispatch without the full provider-setup path, so a session may not be
        pre-registered — a dc session is cheap and needs no libvirt, so it is
        built on demand here rather than requiring that setup.
        """
        try:
            return self.session_for_cluster(cluster_name)
        except ValueError:
            session = create_session('docker-compose', self.config)
            session.project_context = self.project_context()
            self._get_sessions()['docker-compose'] = session
            return session

    def _viewer_session(self, cluster_name: str) -> "ProviderSession":
        """
        The session of *cluster_name* for a verb that only looks (``ps``),
        which is given none: the registered one, or one made here and
        registered, from the config the CLI would give it -- boxman.yml's
        block for the provider, the runtime's keys, the project's block over
        both (:func:`boxman.providers.effective_provider_config`).

        Making a session runs no command. Unlike the CLI, this neither
        refuses a provider under the runtime nor checks the provider's
        config: a verb that only looks never did either.
        """
        try:
            return self.session_for_cluster(cluster_name)
        except ValueError:
            pass
        provider_type = self.provider_type_for_cluster(cluster_name)
        config = dict(self.config or {})
        project_providers = config.get('provider') or {}
        config['provider'] = {
            **project_providers,
            provider_type: effective_provider_config(
                provider_type, (self.app_config or {}).get('providers', {}),
                {provider_type: (project_providers.get(provider_type) or {}).copy()},
                self.get_provider_config_with_runtime),
        }
        session = create_session(provider_type, config)
        session.project_context = self.project_context()
        self._get_sessions()[provider_type] = session
        return session

    def session_for_vm(self, full_vm_name: str) -> Optional["ProviderSession"]:
        """
        Resolve the provider session that manages *full_vm_name*.

        Convenience for flow helpers that only hold a full VM name
        (``bprj__<project>__bprj_<cluster>_<vm>``). A name the config does
        not have -- a VM removed from it, which ``update`` destroys, or a
        domain named on the command line, as ``pxe-boot --vm`` takes -- is
        a VM cluster's: it gets the session the project's VM clusters
        share (:meth:`_shared_session`). Not the default session, which
        on a project whose ``provider:`` section names docker-compose
        first is the docker-compose one.

        Args:
            full_vm_name: The full (project-prefixed) VM name.

        Returns:
            The provider session managing the VM's cluster. For a name the
            config does not have, the session of the VM clusters, or the
            default session when they have none or several. May be
            ``None`` when the name is unknown and no default session has
            been registered — the same NoneType behaviour the old
            ``self.provider`` call sites had.
        """
        cluster_name = self._vm_cluster_map().get(full_vm_name)
        if cluster_name is None:
            return self._shared_session(
                self._vm_clusters if self.config else ())
        return self.session_for_cluster(cluster_name)

    def _shared_session(self, cluster_names) -> Optional["ProviderSession"]:
        """
        The one session that every cluster of *cluster_names* resolves to.

        For what belongs to a kind of cluster but to no cluster the config
        names: a VM removed from the config, a network dropped from it.
        Each is a VM cluster's, so its session is the one those clusters
        have. With no such cluster, with clusters of more than one
        provider, or with one whose provider has no session yet, it is the
        default session, which is what every such site used before.

        Args:
            cluster_names: Names of clusters in the project config.

        Returns:
            The shared session, or the default one (possibly ``None``).
        """
        sessions: list = []
        try:
            for name in cluster_names:
                session = self.session_for_cluster(name)
                if not any(session is seen for seen in sessions):
                    sessions.append(session)
        except ValueError:
            return self.provider
        return sessions[0] if len(sessions) == 1 else self.provider

    def _is_compose_cluster(self, cluster_name: str) -> bool:
        """True if *cluster_name* is provisioned by the docker-compose provider."""
        return self.provider_type_for_cluster(cluster_name) == 'docker-compose'

    #: The clusters this command leaves out: the provider of each lacks the
    #: capability its sub-command needs, and the CLI has said so
    #: (``_refuse_what_no_cluster_can_do`` in ``scripts/app.py``). Neither
    #: :attr:`_vm_clusters` nor ``_select_vm_targets`` hands them on.
    _clusters_left_out: frozenset[str] = frozenset()

    def leave_out(self, cluster_names) -> None:
        """
        Leave *cluster_names* out of this command's work on VMs: the
        sub-command needs what their provider cannot do, and acts on the
        other clusters.

        Args:
            cluster_names: Names of clusters in the project config.
        """
        self._clusters_left_out = frozenset(cluster_names)

    def _vm_names_left_out(self) -> set[str]:
        """The full names of the VMs of the clusters :meth:`leave_out` left
        out of this command."""
        return {name for name, cluster in self._vm_cluster_map().items()
                if cluster in self._clusters_left_out}

    @property
    def _vm_clusters(self) -> dict[str, Any]:
        """
        Clusters handled by a **per-VM** provider (libvirt), less those this
        command leaves out (:meth:`leave_out`).

        The manager's per-VM / per-network lifecycle helpers iterate this
        instead of ``config['clusters']`` so docker-compose clusters (which
        carry ``boxes:``, not ``vms:``, and are provisioned coarsely via the
        ``*_compose_clusters`` helpers) are never fed into the per-VM loops.
        For a libvirt-only project this is exactly ``config['clusters']``, so
        behaviour is unchanged.
        """
        return {
            name: cluster
            for name, cluster in (self.config.get('clusters') or {}).items()
            if not self._is_compose_cluster(name)
            and name not in self._clusters_left_out
        }

    @property
    def _compose_clusters(self) -> dict[str, Any]:
        """docker-compose clusters, in config order (empty for libvirt-only
        projects). A ``@property`` for symmetry with :attr:`_vm_clusters`."""
        return {
            name: cluster
            for name, cluster in (self.config.get('clusters') or {}).items()
            if self._is_compose_cluster(name)
        }

    def _compose_project_for(self, cluster_name: str) -> str:
        """The ``docker compose -p`` project name for a dc cluster, so container
        names can be derived (``<project>-<box>-1``) at inventory-render time
        without a live session or docker query. Single-sourced with the
        session's ``_compose_project`` so the inventory ``ansible_host`` can
        never diverge from the real compose container name."""
        from boxman.providers.docker_compose.session import compose_project_name
        return compose_project_name(self.config, cluster_name)

    def _parallel_worker_limit(self, requested: int | None,
                               n_tasks: int) -> int:
        """
        Resolve how many workers may be alive at once.

        Precedence: explicit *requested*, then ``BOXMAN_MAX_PARALLEL``, then a
        default of ``min(8, cpu_count)``. Each worker costs a python
        interpreter and pushes concurrent libvirt, disk and network work, so
        the default exists to stop a large cluster from starting one process
        per VM. A value <= 0 means "no cap" and restores the old fan-out.

        Args:
            requested: explicit cap from the caller, or ``None`` to resolve
                from the environment / default.
            n_tasks: batch size; the cap is never larger than this.

        Returns:
            The number of children to keep in flight, at least 1.
        """
        if requested is None:
            raw = os.environ.get('BOXMAN_MAX_PARALLEL', '').strip()
            if raw:
                try:
                    requested = int(raw)
                except ValueError:
                    self.logger.warning(
                        f"ignoring non-integer BOXMAN_MAX_PARALLEL={raw!r}")
        if requested is None:
            requested = min(8, os.cpu_count() or 1)
        if requested <= 0:
            return max(1, n_tasks)
        return max(1, min(requested, n_tasks))

    def _run_parallel(self, tasks, op_label='parallel task', max_workers=None,
                      on_result=None):
        """
        Run workers in child processes and report per-task failures.

        Children run in a bounded window — at most ``max_workers`` alive at
        once — and their results are drained *while* they run. Draining only
        after joining every child can deadlock: a worker returning a payload
        larger than the pipe buffer blocks in the queue feeder until the
        parent reads, and the parent is sitting in ``join()``.

        Args:
            tasks: iterable of ``(label, target, args)`` tuples; ``target`` is
                called as ``target(*args)`` in a child process. Labels must be
                unique within the batch.
            op_label: verb phrase used in the per-failure error messages.
            max_workers: cap on concurrently live children; ``None`` resolves
                via :meth:`_parallel_worker_limit`, <= 0 means unbounded.
            on_result: optional ``callable(label, payload)``, called in the
                parent for each success a task *reports*, as soon as its
                result is drained -- before this method returns. A caller that
                must not lose completed work to an interruption (a Ctrl-C
                while other workers are still running) collects here rather
                than from the returned dict. It is not the batch's final word:
                a worker that reported a result and then exited non-zero still
                lands in ``failures``. If it raises, the batch stops as on an
                interruption and it is not called again.

        On any exception -- a Ctrl-C, or *on_result* raising -- the results
        already queued are drained first, the workers still running are
        stopped and reaped, and the exception is re-raised. The queue is not
        read again after that: a worker killed mid-write can leave it
        corrupted.

        Returns:
            ``(results, failures)`` dicts keyed by task label. A task lands in
            ``failures`` when its child raised, exited non-zero, or reported
            no result at all (e.g. it was killed); otherwise the worker's
            return value lands in ``results``. Every failure is logged here —
            callers only need the return value when they react to failures
            (e.g. snapshot restore's retry rounds).
        """
        from multiprocessing.connection import wait
        from queue import Empty

        tasks = list(tasks)
        if not tasks:
            return {}, {}

        limit = self._parallel_worker_limit(max_workers, len(tasks))
        if limit < len(tasks):
            self.logger.debug(
                f"{op_label}: {len(tasks)} tasks, {limit} at a time")

        result_queue: Queue = Queue()
        reported: dict[str, tuple[bool, Any]] = {}
        exitcodes: dict[str, int | None] = {}
        running: dict[str, Process] = {}
        pending = iter(tasks)

        callback_failed = False

        def _record(label, ok, payload) -> None:
            nonlocal callback_failed
            reported[label] = (ok, payload)
            if ok and on_result is not None and not callback_failed:
                try:
                    on_result(label, payload)
                except Exception:
                    callback_failed = True
                    raise

        def _drain() -> None:
            """Move everything already queued into *reported*."""
            while True:
                try:
                    label, ok, payload = result_queue.get_nowait()
                except Empty:
                    return
                _record(label, ok, payload)

        try:
            while True:
                while len(running) < limit:
                    try:
                        label, target, args = next(pending)
                    except StopIteration:
                        break
                    proc = Process(
                        target=_parallel_worker,
                        args=(result_queue, label, target, args))
                    proc.start()
                    running[label] = proc

                if not running:
                    break

                # Wake on the first child to exit, but time out so the queue
                # is drained regularly even while every child is working.
                wait([proc.sentinel for proc in running.values()],
                     timeout=_PARALLEL_POLL_INTERVAL)
                _drain()
                for label in [lbl for lbl, proc in running.items()
                              if not proc.is_alive()]:
                    proc = running.pop(label)
                    proc.join()
                    exitcodes[label] = proc.exitcode

            # Every child has exited; collect results its feeder thread
            # flushed on the way out.
            while len(reported) < len(tasks):
                try:
                    label, ok, payload = result_queue.get(
                        timeout=_PARALLEL_RESULT_TIMEOUT)
                except Empty:
                    # A child exited without reporting (killed, or the queue
                    # broke) — the per-task loop below marks it as failed.
                    break
                _record(label, ok, payload)
        except BaseException:
            self._abandon_parallel(op_label, running, _drain)
            raise

        results: dict[str, Any] = {}
        failures: dict[str, str] = {}
        for label, _target, _args in tasks:
            if exitcodes.get(label) != 0:
                failures[label] = (
                    f"worker exited with code {exitcodes.get(label)}")
            elif label not in reported:
                failures[label] = "worker exited without reporting a result"
            else:
                ok, payload = reported[label]
                if ok:
                    results[label] = payload
                else:
                    failures[label] = str(payload)

        for label, reason in failures.items():
            self.logger.error(f"{op_label} failed for {label}: {reason}")
        return results, failures

    def _abandon_parallel(self, op_label, running, drain) -> None:
        """
        Clean up after :meth:`_run_parallel` was interrupted.

        Drains what finished workers already queued, so an ``on_result``
        caller keeps it, then stops and reaps every worker still running,
        so none outlives the batch. Nothing here raises, not even a second
        Ctrl-C: SIGINT is ignored until the cleanup is done, then the
        caller's handler is back. The caller is already propagating the
        exception that got it here, and the workers must be stopped either
        way.
        """
        try:
            previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        except ValueError:
            # not the main thread, which is where SIGINT is handled anyway
            previous = _NOT_IGNORED
        try:
            self._stop_parallel(op_label, running, drain)
        finally:
            if previous is not _NOT_IGNORED:
                signal.signal(signal.SIGINT,
                              signal.SIG_DFL if previous is None else previous)

    def _stop_parallel(self, op_label, running, drain) -> None:
        """The body of :meth:`_abandon_parallel`, with SIGINT ignored."""
        try:
            drain()
        except BaseException as exc:
            self.logger.debug(
                f"{op_label}: could not collect queued results while "
                f"stopping: {exc!r}")
        alive = [proc for proc in running.values() if proc.is_alive()]
        if alive:
            self.logger.warning(
                f"{op_label}: stopping {len(alive)} worker(s) still running")
        # each stops the command it runs first, as on a Ctrl-C (#294)
        stop_workers(running.values(), slack=_PARALLEL_STOP_TIMEOUT)

    def _vm_cluster_map(self) -> dict[str, str]:
        """
        Map every full VM name of this project to its cluster name.

        Uses the same name construction as the provision/destroy flows
        (``bprj__<project>__bprj_<cluster>_<vm>``) so call sites that
        only hold a full VM name (e.g. the post-provision start retry
        loop) can resolve the owning cluster without parsing names.

        Returns:
            Mapping of full VM name to cluster name. Empty when the
            config is unset or has no ``project`` (e.g. the import-image
            provider-slice config) so :meth:`session_for_vm` cleanly
            falls back to the default session instead of raising.
        """
        config = self.config or {}
        if 'project' not in config:
            return {}
        prj_name = f'bprj__{config["project"]}__bprj'
        return {
            f"{prj_name}_{cluster_name}_{vm_name}": cluster_name
            for cluster_name, cluster in (config.get('clusters') or {}).items()
            for vm_name in (cluster.get('vms') or {}).keys()
        }

    @property
    def runtime(self) -> str:
        """Return the runtime environment name."""
        return self._runtime_name

    @runtime.setter
    def runtime(self, value: str) -> None:
        """Set the runtime environment name and reset the cached instance."""
        self._runtime_name = value
        self._runtime_instance = None  # force re-creation

    @property
    def runtime_instance(self) -> RuntimeBase:
        """
        Return the runtime instance, creating it on first access.

        The runtime config is taken from ``app_config`` if available.
        """
        if self._runtime_instance is None:
            runtime_config = (self.app_config or {}).get("runtime_config", {})
            self._runtime_instance = create_runtime(
                self._runtime_name, config=runtime_config
            )
        return self._runtime_instance

    @property
    def netlab(self) -> ContainerlabManager | None:
        """Return the ContainerlabManager for this project, or ``None``.

        Created lazily on first access when ``conf.yml`` has a
        ``containerlab:`` block with ``enabled: true`` (default).
        """
        if self._netlab is not None:
            return self._netlab
        if not self.config:
            return None
        lab_config = self.config.get("containerlab")
        if not lab_config or not lab_config.get("enabled", True):
            return None

        workspace_path = (self.config.get("workspace", {}) or {}).get("path")
        workdir = workspace_path or os.path.dirname(self.config_path or ".") or "."
        # The workdir must be absolute: containerlab resolves relative
        # startup-config paths in the topology against the topology file's
        # own directory, so a relative workdir would emit paths like
        # ``netlab/configs/x.cfg`` that containerlab then looks up as
        # ``netlab/netlab/configs/x.cfg``.
        workdir = os.path.abspath(os.path.expanduser(workdir))
        jinja_env = create_jinja_env(workdir)
        self._netlab = ContainerlabManager(
            lab_config=lab_config,
            workdir=workdir,
            jinja_env=jinja_env,
        )
        return self._netlab

    def get_provider_config_with_runtime(
        self, provider_config: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Return a copy of *provider_config* enriched with runtime metadata.

        This should be called before passing the config to provider command
        classes (``VirshCommand``, ``VirtInstallCommand``, etc.) so they
        know how to wrap commands.

        Args:
            provider_config: The raw provider configuration dict.

        Returns:
            A new dict with ``runtime`` and related keys injected.
        """
        return self.runtime_instance.inject_into_provider_config(provider_config)

    def project_context(self) -> ProjectContext:
        """
        What a session is told of this project
        (:class:`~boxman.project_context.ProjectContext`). Whoever makes a
        session sets it, once the runtime is named: a session never reads
        the manager.
        """
        return ProjectContext(
            project=(self.config or {}).get('project'),
            config_path=self.config_path,
            runtime_name=self._runtime_name,
            runtime=self.runtime_instance,
            cache=self.cache)

    ### register/un-register the project in the cache
    def register_project_in_cache(self) -> None:
        """
        Register the project in the Boxman cache.

        This method saves the project configuration to the cache for later use.

        Raises:
            RuntimeError: If the project is already registered in the cache.
        """
        success = self.cache.register_project(
            project_name=self.config['project'],
            config_fpath=self.config_path,
            runtime=self._runtime_name)

        if success is False:
            raise RuntimeError(
                f"Project '{self.config['project']}' is already in the cache. "
                f"Deprovision it first with: boxman deprovision"
            )

    def unregister_from_cache(self) -> None:
        """
        Register the project in the Boxman cache.

        This method saves the project configuration to the cache for later use.
        """
        self.cache.unregister_project(project_name=self.config['project'])
