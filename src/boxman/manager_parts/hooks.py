"""Host-side lifecycle tasks around ``boxman up``.

The CLI may prepare its runtime before entering the manager. A hooked up
holds a per-user project lock, records UUID receipts, and acknowledges them
only after all post_up tasks complete. Unconsumed receipts survive a retry
only for resources whose UUID is unchanged. See doc/hooks.md for ordering,
environment, interruption and recovery limits.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import tempfile
import time
import uuid
from typing import Any

from boxman import config_cache
from boxman.exceptions import ConfigError, HookError, ProvisionError
from boxman.providers.libvirt.virsh_parse import parse_domain_listing
from boxman.task_runner import TaskRunner

#: the phases ``hooks:`` may name, in the order ``up`` runs them
HOOK_PHASES = ('pre_up', 'post_up')

#: the file, in the workspace, that hands ``post_up`` hooks what ``up`` did
UP_RECORD_NAME = 'boxman-up-record.json'

#: bumped when the record's layout changes incompatibly
UP_RECORD_VERSION = 1


class HooksMixin:
    """``hooks:`` validation, hook execution and the ``up`` record."""

    _networks_created: set[str] | None
    _up_carried: dict[str, dict[str, str]]

    def validate_hooks_config(self) -> None:
        """Check ``hooks:`` before anything runs.

        Raises:
            ConfigError: ``hooks`` is not a mapping, names a phase other than
                ``pre_up``/``post_up``, a phase is not a list of task names,
                or a name is not a task of this config with a ``command``.
        """
        hooks = (self.config or {}).get('hooks')
        if hooks is None:
            return
        if not isinstance(hooks, dict):
            raise ConfigError(
                "'hooks' must be a mapping of phase to a list of task names, "
                f"e.g. hooks: {{pre_up: [check]}}; got {type(hooks).__name__}")
        unknown = sorted(set(hooks) - set(HOOK_PHASES))
        if unknown:
            raise ConfigError(
                f"hooks: unknown phase(s) {', '.join(map(str, unknown))}; "
                f"supported: {', '.join(HOOK_PHASES)}")
        tasks = (self.config or {}).get('tasks') or {}
        for phase in HOOK_PHASES:
            names = hooks.get(phase)
            if names is None:
                continue
            if not isinstance(names, list) or not all(
                    isinstance(name, str) and name for name in names):
                raise ConfigError(
                    f"hooks.{phase} must be a list of task names")
            # tasks: is only checked when a hook names one: empty hooks are
            # no hooks, and up must behave exactly as without the key
            if names and not isinstance(tasks, dict):
                raise ConfigError("'tasks' must be a mapping of task name to task")
            for name in names:
                task = tasks.get(name)
                if task is None:
                    available = ', '.join(tasks) or '(none)'
                    raise ConfigError(
                        f"hooks.{phase} names task '{name}', which is not "
                        f"defined under tasks: (available: {available})")
                command = task.get('command') if isinstance(task, dict) else None
                if not isinstance(command, str) or not command.strip():
                    raise ConfigError(
                        f"hooks.{phase}: task '{name}' needs a command, a "
                        f"non-empty string (got {type(command).__name__})")
                workdir = task.get('workdir')
                if workdir is not None and not isinstance(workdir, str):
                    raise ConfigError(
                        f"hooks.{phase}: task '{name}' has a workdir that is "
                        "not a path")

    def _hook_tasks(self, phase: str) -> list[str]:
        """The task names configured for *phase* (validated), in order."""
        return list(((self.config or {}).get('hooks') or {}).get(phase) or [])

    def has_hooks(self) -> bool:
        """Whether any hook is configured."""
        return any(self._hook_tasks(phase) for phase in HOOK_PHASES)

    def _config_dir(self) -> str:
        """The directory of the project's conf.yml: where hooks run."""
        path = getattr(self, 'config_path', None)
        if path:
            return os.path.dirname(os.path.abspath(os.path.expanduser(path)))
        return os.environ.get('BOXMAN_CONF_DIR') or os.getcwd()

    def run_hooks(self, phase: str, env: dict[str, str]) -> None:
        """Run the *phase* hooks in order; stop at the first failure.

        Each runs through :class:`~boxman.task_runner.TaskRunner` in the
        task's own ``workdir`` if it sets one, else in the directory of
        conf.yml (the workspace may not exist yet). ``post_up`` hooks get the
        workspace environment as ``boxman run`` does; ``pre_up`` hooks run
        before project provisioning, with the process environment only. Both get
        *env* and ``BOXMAN_HOOK=<phase>``.

        Raises:
            HookError: a hook exited non-zero or could not be launched.
        """
        names = self._hook_tasks(phase)
        if not names:
            return
        runner = TaskRunner(config=self.config)
        for name in names:
            self.logger.status(f"{phase} hook: running task '{name}'")
            where = ("before provisioning or starting project resources"
                     if phase == 'pre_up' else
                     "after boxman up brought the infrastructure up; "
                     "it stays as it is, and the next boxman up runs "
                     "the post_up hooks again")
            try:
                rc = runner.run(
                    name,
                    extra_env=dict(env, BOXMAN_HOOK=phase),
                    cwd=self._config_dir(),
                    workspace_env=(phase != 'pre_up'),
                    stoppable=True,
                )
            except (OSError, RuntimeError, ConfigError) as exc:
                raise HookError(
                    f"{phase} hook '{name}' could not be run: {exc}; "
                    f"boxman up stopped {where}") from exc
            if rc != 0:
                raise HookError(
                    f"{phase} hook '{name}' failed (exit {rc}); boxman up "
                    f"stopped {where}")
            self.logger.status(f"{phase} hook: task '{name}' succeeded")

    # ---- the up record ------------------------------------------------------
    def _project_network_names(self) -> list[str]:
        """Full libvirt names of the networks the project's libvirt
        clusters declare."""
        names = []
        for cluster_name, cluster in self._vm_clusters.items():
            if not self._has_networks(cluster_name):
                continue
            for network_name in (cluster.get('networks') or {}):
                names.append(self.full_network_name(
                    project_config=self.config, cluster_name=cluster_name,
                    network_name=network_name))
        return names

    def project_inventory(self) -> dict[str, dict[str, str]]:
        """UUIDs of the project's libvirt domains and networks that exist.

        Only the names the config declares are looked at. Complete listings
        are read with their exit status checked: a failed query is an error,
        never an absent resource.

        Returns:
            ``{"domains": {name: uuid}, "networks": {name: uuid}}``.

        Raises:
            ProvisionError: libvirt could not be read.
        """
        inventory: dict[str, dict[str, str]] = {'domains': {}, 'networks': {}}
        if not self._has_libvirt_clusters():
            return inventory
        virsh = self._virsh()
        listing = virsh.execute('list', '--all', '--uuid', '--name', warn=True)
        domains = parse_domain_listing(listing.stdout) if listing.ok else None
        if domains is None:
            raise ProvisionError(
                "cannot record what boxman up created: the libvirt domain "
                f"list could not be read ({(listing.stderr or '').strip()})")
        by_name = dict(domains)
        for name in self._get_project_vm_names():
            if name in by_name:
                inventory['domains'][name] = by_name[name]
        nets = virsh.execute('net-list', '--all', '--name', warn=True)
        if not nets.ok:
            raise ProvisionError(
                "cannot record what boxman up created: the libvirt network "
                f"list could not be read ({(nets.stderr or '').strip()})")
        listed = {line.strip() for line in nets.stdout.splitlines() if line.strip()}
        for name in self._project_network_names():
            if name not in listed:
                continue
            res = virsh.execute('net-uuid', name, warn=True)
            net_uuid = (res.stdout or '').strip() if res.ok else ''
            if not net_uuid:
                raise ProvisionError(
                    f"cannot record what boxman up created: the uuid of "
                    f"network {name} could not be read")
            inventory['networks'][name] = net_uuid
        return inventory

    @staticmethod
    def _created_between(before: dict, after: dict) -> dict[str, dict[str, str]]:
        """What *after* has that *before* did not, by name and uuid: a
        resource recreated under the same name counts as created."""
        return {kind: {name: uid for name, uid in after[kind].items()
                       if before[kind].get(name) != uid}
                for kind in ('domains', 'networks')}

    def up_record_path(self) -> str:
        """Where the up record goes, as an absolute path: the workspace
        (relative to where boxman runs, as boxman resolves it), else conf.yml's
        dir. Hooks run elsewhere, so they must get an absolute path."""
        workspace = ((self.config or {}).get('workspace') or {}).get('path')
        if workspace:
            return os.path.abspath(os.path.join(os.path.expanduser(workspace), UP_RECORD_NAME))
        return os.path.abspath(os.path.join(self._config_dir(), UP_RECORD_NAME))

    def up_lock_path(self) -> str:
        """The per-project lock every hooked ``up`` holds, in boxman's
        per-user cache: independent of the workspace, which may not exist."""
        cache = getattr(getattr(self, 'cache', None), 'cache_dir', None) \
            or os.path.expanduser(config_cache.DEFAULT_CACHE_DIR)
        project = str((self.config or {}).get('project') or 'unnamed')
        safe = ''.join(c if c.isalnum() or c in '._-' else '_' for c in project)
        return os.path.join(cache, 'locks', f'up-{safe}.lock')

    @contextlib.contextmanager
    def _up_lock(self):
        """Hold the project's up lock, or fail at once if another has it."""
        path = self.up_lock_path()
        fd = None
        try:
            try:
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise HookError(
                    f"another boxman up of project "
                    f"'{(self.config or {}).get('project')}' is running "
                    f"(it holds {path}); project provisioning has not started") from exc
            except OSError as exc:
                raise HookError(
                    f"cannot take the up lock {path}: {exc}; "
                    "project provisioning has not started") from exc
            yield
        finally:
            if fd is not None:
                os.close(fd)

    def write_up_record(self, run_id: str, status: str, force: bool,
                        created: dict | None, present: dict | None) -> str | None:
        """Write the up record atomically, 0600; return its path.

        Returns None, writing nothing, when its directory does not exist
        (an ``up`` that failed before creating the workspace created
        nothing to record).
        """
        path = self.up_record_path()
        directory = os.path.dirname(path)
        if not os.path.isdir(directory):
            return None
        record = {
            'boxman_up_record': UP_RECORD_VERSION,
            'project': (self.config or {}).get('project'),
            'run_id': run_id,
            'status': status,
            'force': force,
            'finished_at': datetime.datetime.now(datetime.timezone.utc)
                           .strftime('%Y-%m-%dT%H:%M:%SZ'),
            'created': created,
            'present': present,
        }
        record['carried'] = getattr(self, '_up_carried', {'domains': {}, 'networks': {}})
        self._write_up_json(path, record)
        return path

    @staticmethod
    def _write_up_json(path: str, record: dict) -> None:
        """Publish a private record atomically; failed writes keep the old one."""
        fd, tmp = tempfile.mkstemp(prefix='.boxman-up-record.', dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, 'w') as fobj:
                os.fchmod(fobj.fileno(), 0o600)
                json.dump(record, fobj, indent=2, sort_keys=True)
                fobj.write('\n')
                fobj.flush()
                os.fsync(fobj.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def up_pending_path(self) -> str:
        """A durable, unconsumed handoff, independent of workspace writes."""
        scope = json.dumps(self._up_scope(), sort_keys=True).encode()
        digest = hashlib.sha256(scope).hexdigest()[:20]
        return self.up_lock_path() + f'.{digest}.pending.json'

    def _up_scope(self) -> dict:
        return {
            'config': os.path.abspath(self.config_path) if self.config_path else self._config_dir(),
            'runtime': self.runtime_instance.name,
            'libvirt': self._libvirt_provider_config().get('uri') or 'qemu:///system',
        }

    def _read_up_pending(self) -> dict | None:
        path = self.up_pending_path()
        try:
            with open(path) as stream:
                record = json.load(stream)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise HookError(f"cannot read pending up record {path}: {exc}") from exc
        if (not isinstance(record, dict) or record.get('boxman_up_record') != 1
                or record.get('project') != self.config.get('project')
                or record.get('scope') != self._up_scope()
                or not record.get('post_up_pending')
                or not isinstance(record.get('created'), dict)
                or any(not isinstance(record['created'].get(kind), dict)
                       for kind in ('domains', 'networks'))):
            raise HookError(f"invalid pending up record {path}; inspect it before retrying")
        return record

    def _save_up_pending(self, run_id, status, force, created, present) -> None:
        self._write_up_json(self.up_pending_path(), {
            'boxman_up_record': UP_RECORD_VERSION, 'scope': self._up_scope(),
            'project': self.config.get('project'), 'run_id': run_id,
            'status': status, 'force': force, 'post_up_pending': True,
            'created': created, 'present': present,
        })

    def _inventory_after_up(self) -> dict:
        # A transient observation must not discard the only chance to record
        # creation. Retry while this run still owns the project lock. Never
        # infer UUIDs later from names if both reads failed.
        try:
            return self.project_inventory()
        except ProvisionError as exc:
            self.logger.warning(f"retrying the inventory after up in 2 seconds: {exc}")
            time.sleep(2)
            return self.project_inventory()

    def up_with_hooks(self, cli_args: Any, up_body) -> None:
        """Run *up_body* between hooks while holding the per-project lock.

        Without hooks, call the body alone. With post-hooks, persist the
        observed creation UUIDs before dispatch and acknowledge them only
        after the last hook succeeds. A failed body runs no post-hooks.
        """
        self.validate_hooks_config()
        if not self.has_hooks():
            return up_body(cli_args)
        with self._up_lock():
            return self._up_with_hooks_locked(cli_args, up_body)

    def _created_by_this_up(self, before: dict, after: dict) -> dict[str, dict[str, str]]:
        """What this ``up`` created, from its own successful operations only:
        a provision it ran (every resource it left with a new UUID), and on
        the other paths (start, resume, reconcile) the networks that
        ``reconcile_networks`` created or recreated. Resources that merely
        appeared meanwhile are never claimed."""
        diff = self._created_between(before, after)
        if getattr(self, '_provision_ran', False):
            return diff
        made = getattr(self, '_networks_created', None) or set()
        return {'domains': {},
                'networks': {name: uid for name, uid in diff['networks'].items() if name in made}}

    def _up_with_hooks_locked(self, cli_args: Any, up_body) -> None:
        try:
            return self._run_hooked_up(cli_args, up_body)
        finally:
            self._networks_created = None   # track only inside a hooked up

    def _run_hooked_up(self, cli_args: Any, up_body) -> None:
        run_id = uuid.uuid4().hex
        force = bool(getattr(cli_args, 'force', False))
        has_post = bool(self._hook_tasks('post_up'))
        pending = self._read_up_pending() if has_post else None
        env = {
            'BOXMAN_UP_RUN_ID': run_id, 'BOXMAN_UP_FORCE': '1' if force else '0',
            'BOXMAN_CONF_DIR': self._config_dir(),
            'BOXMAN_CONF_FILE': os.path.abspath(self.config_path) if self.config_path else '',
            'BOXMAN_RUNTIME': self.runtime_instance.name,
            'BOXMAN_PROJECT': str(self.config.get('project') or ''),
            'BOXMAN_UP_RECORD': '',
            'BOXMAN_UP_PENDING_RECORD': self.up_pending_path() if pending else '',
        }
        self.run_hooks('pre_up', env)
        if not has_post:
            return up_body(cli_args)
        before = self.project_inventory()
        self._provision_ran = False
        self._networks_created = set()
        self._up_carried = {'domains': {}, 'networks': {}}

        def claims(after):
            # Keep only receipts whose UUID survived both observations. A
            # different resource under an old name is never carried forward.
            previous = pending['created'] if pending else {'domains': {}, 'networks': {}}
            self._up_carried = {
                kind: {name: uid for name, uid in previous[kind].items()
                       if before[kind].get(name) == uid and after[kind].get(name) == uid}
                for kind in ('domains', 'networks')}
            fresh = self._created_by_this_up(before, after)
            return {kind: {**self._up_carried[kind], **fresh[kind]}
                    for kind in ('domains', 'networks')}

        try:
            result = up_body(cli_args)
        except (Exception, KeyboardInterrupt):
            try:
                after = self._inventory_after_up()
                created = claims(after)
                # A failed retry must not invalidate an unchanged receipt
                # from an earlier successful up. Pre-hooks may need that
                # success evidence before the post-hook ever saved its own
                # ownership file. The workspace record still describes this
                # failed invocation, with its own run ID.
                if not (pending and pending['created'] == created):
                    self._save_up_pending(run_id, 'failed', force, created, after)
                self.write_up_record(run_id, 'failed', force, created, after)
            except Exception as exc:   # never hide why up failed
                self.logger.warning(f"could not write the up record of a failed up: {exc}")
            raise
        after = self._inventory_after_up()
        created = claims(after)
        try:
            self._save_up_pending(run_id, 'succeeded', force, created, after)
        except OSError as exc:
            raise HookError(
                f"cannot persist pending up receipt: {exc}; the infrastructure is up; "
                "post_up hooks did not run; inspect ownership before retrying") from exc
        try:
            path = self.write_up_record(run_id, 'succeeded', force, created, after)
        except OSError as exc:
            raise HookError(
                f"cannot write the up record: {exc}; the infrastructure is up; "
                "the next boxman up runs the post_up hooks again") from exc
        if path is None:
            raise HookError(
                f"cannot hand the post_up hooks a record: {os.path.dirname(self.up_record_path())} "
                "does not exist after boxman up")
        self.logger.info(f"up record written to {path}")
        self.run_hooks('post_up', dict(env, BOXMAN_UP_RECORD=path, BOXMAN_UP_PENDING_RECORD=''))
        try:
            os.unlink(self.up_pending_path())
        except OSError as exc:
            raise HookError(f"post_up hooks succeeded but cannot acknowledge {self.up_pending_path()}: "
                            f"{exc}; hooks may run again") from exc
        return result
