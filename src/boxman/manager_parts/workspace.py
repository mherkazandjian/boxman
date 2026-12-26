"""Workspace defaults, workdir bookkeeping, and managed files for BoxmanManager."""





import contextlib
import os
import stat

from boxman import log
from boxman.exceptions import ConfigError, ProvisionError
from boxman.utils.env_loader import (
    files_key_path,
    shell_assignments,
    workspace_file_path,
)
from boxman.utils.hostnames import ssh_alias
from boxman.utils.io import mkstemp_in, write_files
from boxman.utils.retained_tree import identity


def _as_opened(path: str) -> str:
    """*path* as the kernel opens it, for a message only: its directory
    with symlinks resolved, or as written if that cannot be told."""
    try:
        directory = os.path.realpath(os.path.dirname(path), strict=True)
    except OSError:
        return path
    return os.path.join(directory, os.path.basename(path))


class WorkspaceMixin:

    def _settle_workdir_spellings(self, workspace: dict,
                                  clusters: dict) -> None:
        """
        Respell ``workspace.path`` and each explicit cluster ``workdir`` in
        the config once, as the config is loaded, so every writer and
        teardown reads the same one: by the rule of the files ``workspace:``
        names, :func:`~boxman.utils.env_loader.workspace_file_path`, with no
        root -- ``~`` expanded, made absolute against the current directory,
        and ``..`` folded as written, not through a symlink (#294 finding
        4). Every path boxman derives from them, by that rule or
        :func:`~boxman.utils.env_loader.files_key_path`, was already folded
        so: the disks (``libvirt_disk_source``, virt-install's own paths),
        the ``files:``, the pools and the tree ``destroy`` removes. Only the
        SSH key pair, ``ssh_config``, the memory images and a docker-compose
        cluster's files took the root as given, which the kernel resolves
        through ``link/..`` to another directory. With no ``..`` after a
        symlink the two name the same directory, and the spelling is kept.

        Every spelling as written that differs from its new one is kept, by
        the new one, and so is the one a workdir derived from
        ``workspace.path`` had: a boxman before this fix wrote some files
        by it, where the kernel resolves it (:meth:`_split_files`). Added to
        what an earlier call kept: a second call finds the config settled
        already, and has nothing to add.
        """
        as_written: dict[str, list[str]] | None = getattr(
            self, '_workdirs_as_written', None)
        if as_written is None:
            as_written = self._workdirs_as_written = {}

        def keep(spelled, path):
            if path != spelled and path not in as_written.get(spelled, []):
                as_written.setdefault(spelled, []).append(path)

        def settle(path):
            if not isinstance(path, str) or not path:
                return path
            spelled = workspace_file_path(path, None)
            keep(spelled, path)
            return spelled

        written_ws = None
        if isinstance(workspace, dict) and workspace.get('path'):
            written_ws = workspace['path']
            workspace['path'] = settle(written_ws)
        for name, cluster in (clusters or {}).items():
            if not isinstance(cluster, dict):
                continue
            if cluster.get('workdir'):
                cluster['workdir'] = settle(cluster['workdir'])
            elif isinstance(written_ws, str):
                # derived from workspace.path in resolve_workspace_defaults
                keep(os.path.join(workspace['path'], name),
                     os.path.join(written_ws, name))

    def _split_files(self) -> list[tuple[str, str, str, bool]]:
        """
        ``(directory, name, old directory, copied)`` for each file a boxman
        before #294's fix wrote by a workdir's spelling as written, where
        the kernel resolves it, when that is another directory than the one
        boxman now uses. *copied*: the SSH key pair and ``ssh_config`` of
        the VMs' clusters, and a docker-compose cluster's
        ``docker-compose.yml`` and ``snapshots.json``, which a project still
        needs (:meth:`adopt_files_left_by_split`); not a VM cluster's
        ``global_authorized_keys``, public keys that the next ssh setup
        writes again, which is only named. Everything else it wrote was
        already spelled with ``..`` folded.
        """
        as_written = getattr(self, '_workdirs_as_written', None) or {}
        ws_path = (self.config.get('workspace') or {}).get('path')
        groups: list[tuple[str, list[str], bool]] = []
        for cluster in self._vm_clusters.values():
            key = cluster.get('admin_key_name', 'id_ed25519_boxman')
            groups.append((ws_path or cluster.get('workdir'),
                           [key, f"{key}.pub",
                            cluster.get('ssh_config', 'ssh_config')], True))
            groups.append((cluster.get('workdir'),
                           ['global_authorized_keys'], False))
        for cluster in self._compose_clusters.values():
            groups.append((cluster.get('workdir'),
                           ['docker-compose.yml', 'snapshots.json'], True))
        found: list[tuple[str, str, str, bool]] = []
        for directory, names, copied in groups:
            for written in as_written.get(directory, []):
                old_dir = os.path.expanduser(written)
                if os.path.realpath(old_dir) == os.path.realpath(directory):
                    continue
                for fname in names:
                    entry = (directory, fname, old_dir, copied)
                    if entry not in found:
                        found.append(entry)
        return found

    def _split_workdirs(self, clusters=None) -> list[str]:
        """
        Each VM cluster's workdir (of *clusters*, by name, if given) as a
        boxman before #294's fix spelled it, where the kernel resolves that
        to another directory than the one boxman now uses: it wrote the
        memory images of snapshots there (``cluster_memory_snapshot_dir``
        took the workdir as written), so a teardown looks there for them as
        in a ``memory_snapshot_dir``, and ``snapshot prune`` scans it.
        """
        as_written = getattr(self, '_workdirs_as_written', None) or {}
        found: list[str] = []
        for name, cluster in self._vm_clusters.items():
            if clusters is not None and name not in clusters:
                continue
            directory = cluster.get('workdir')
            for written in as_written.get(directory, []):
                old_dir = os.path.expanduser(written)
                if (os.path.realpath(old_dir) != os.path.realpath(directory)
                        and old_dir not in found):
                    found.append(old_dir)
        return found

    def adopt_files_left_by_split(self) -> None:
        """
        Copy each file :meth:`_split_files` names into the directory boxman
        now uses, where it is missing there, for a project an earlier boxman
        made there -- that directory, or the workspace, holds the runtime
        marker ``provision`` leaves (:attr:`RUNTIME_SENTINEL_FILENAME`); a
        directory that is merely there may be a new project's, and the
        other one another project's: its running VMs trust that key pair,
        and a compose cluster is torn down by that file. A symlink there is
        read through, as boxman used it.

        Asked by the CLI for a verb that uses those files
        (``Verb.uses_workspace_files``), once nothing has refused it: not at
        load, so ``conf``, ``ps`` and a verb refused leave the workspace as
        it is, and the notice is printed by the verb that makes the copy.

        Copied, never moved: the original, outside the workspace, may be in
        use; it stays, and is named at teardown
        (:meth:`_name_files_left_by_split`). The copy is made under a
        private name and published with ``link``, so a failed one is never
        left under the file's name, and nothing already there is replaced.
        """
        ws_path = ((self.config or {}).get('workspace') or {}).get('path')

        def made_here(path):
            return bool(path) and os.path.isfile(
                os.path.join(path, self.RUNTIME_SENTINEL_FILENAME))

        for directory, name, old_dir, copied in self._split_files():
            # the old one as the kernel opened it; the new one where boxman
            # now writes it
            new = workspace_file_path(name, directory)
            old = os.path.join(old_dir, name)
            if not copied or not (made_here(directory) or made_here(ws_path)):
                continue
            try:
                os.lstat(new)
                continue
            except FileNotFoundError:
                pass
            except OSError:
                continue
            try:
                st = os.stat(old)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            staged = None
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                with open(old, 'rb') as src:
                    data = src.read()
                # a name of its own, made here: only a file this call
                # created is ever removed below
                fd, staged = mkstemp_in(os.path.dirname(new),
                                        prefix='.boxman-copy.')
                with os.fdopen(fd, 'wb') as dst:
                    os.fchmod(dst.fileno(), stat.S_IMODE(st.st_mode))
                    dst.write(data)
                    dst.flush()
                    os.fsync(dst.fileno())
                try:
                    os.link(staged, new)
                except FileExistsError:
                    # another boxman published it meanwhile: nothing is
                    # replaced, and nothing failed
                    continue
            except OSError as exc:
                self.logger.warning(
                    f"could not copy {old} to {new} ({exc.strerror or exc}): "
                    f"an earlier boxman wrote it where the kernel resolves "
                    f"the workdir as written, and boxman now uses "
                    f"{directory}; copy it there by hand")
                continue
            finally:
                if staged is not None:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(staged)
            # a link (a key pointing at the user's own) becomes key
            # material of its own here, perhaps on another filesystem: said
            linked = (f". It was a link to {os.path.realpath(old)}: the copy "
                      f"is a file of its own, holding what that holds"
                      if os.path.islink(old) else "")
            self.logger.warning(
                f"copied {old} ({_as_opened(old)}) to {new}: an earlier "
                f"boxman wrote it where the kernel resolves the workdir as "
                f"written, and boxman now uses {directory} (.. folded as "
                f"written, #294). The original stays, and is named when the "
                f"project is torn down{linked}")

    def _name_files_left_by_split(self) -> list[str]:
        """
        The warnings naming each file :meth:`_split_files` names that is
        still where an earlier boxman wrote it. They are named, not
        removed: that directory is outside the workspace, and may be
        another project's.
        """
        warnings = []
        for directory, name, old_dir, _copied in self._split_files():
            old = os.path.join(old_dir, name)
            try:
                os.lstat(old)
            except FileNotFoundError:
                continue
            except OSError as exc:
                warnings.append(
                    f"could not tell whether {old} is there "
                    f"({exc.strerror or exc}); an earlier boxman may have "
                    f"written it there, where the kernel resolves the "
                    f"workdir as written (boxman now uses {directory}); if "
                    f"it is there and no other project uses it, remove it "
                    f"by hand")
                continue
            warnings.append(
                f"left {old} ({_as_opened(old)}) in place: an earlier boxman "
                f"wrote it there, where the kernel resolves the workdir as "
                f"written, and boxman now uses {directory} (.. folded as "
                f"written); remove it by hand if no other project uses it")
        return warnings

    def resolve_workspace_defaults(self) -> None:
        """
        Resolve workspace defaults for each cluster.

        For each cluster:
        - If workdir is not set, default to workspace.path / cluster_name
        - Auto-generate a per-cluster ``inventory/01-hosts.yml`` (location
          overridable via the cluster's ``inventory:`` key) containing ONLY
          that cluster's hosts, so per-cluster Ansible runs are isolated.

        At the workspace level (written to workspace.path):
        - Auto-generate env.sh, ansible.cfg, and a combined
          inventory/01-hosts.yml spanning every cluster (used for
          project-wide ops and ``boxman ssh`` alias resolution).
        """
        config = self.config
        workspace = config.get('workspace', {})
        clusters = config.get('clusters', {})
        self._settle_workdir_spellings(workspace, clusters)
        workspace_path = workspace.get('path', '')

        # workspace-level files (written to workspace.path)
        ws_files = workspace.setdefault('files', {})

        custom_ansible_config = workspace.get('ansible_config')
        custom_inventory = workspace.get('inventory')
        env_sh_key, ansible_cfg_key, inventory_key = self._generated_keys()

        for cluster_name, cluster in clusters.items():
            # resolve workdir: explicit > workspace.path/cluster_name (for both
            # libvirt and docker-compose clusters).
            if 'workdir' not in cluster:
                if workspace_path:
                    cluster['workdir'] = os.path.join(workspace_path, cluster_name)
                else:
                    self.logger.warning(
                        f"cluster '{cluster_name}' has no workdir and "
                        f"workspace.path is not set"
                    )

        # --- inventory generation ---
        # Project-wide host ordering, once, so a host's boxman_alias is
        # identical in the combined and per-cluster inventories (and lines up
        # with the node<N> ssh_config aliases). Rows are (cluster, name,
        # host_key, extra_vars): libvirt VMs reach via ssh (no extra vars);
        # docker-compose containers reach via the community.docker connection
        # to the deterministic compose container name (<project>-<box>-1).
        all_hosts: list[tuple[str, str, str, dict]] = []
        for cname, cluster in clusters.items():
            if self._is_compose_cluster(cname):
                project = self._compose_project_for(cname)
                for box in (cluster.get('boxes') or {}):
                    all_hosts.append((cname, box, f'{cname}_{box}', {
                        'ansible_connection': 'community.docker.docker',
                        'ansible_host': f'{project}-{box}-1',
                    }))
            else:
                for vm_name, vm_info in (cluster.get('vms') or {}).items():
                    host_key = f'{cname}_{vm_name}'
                    # ssh_config names the VM's Host block after its
                    # hostname:, the inventory after its key: where the two
                    # differ, ansible_host points ssh at the block (#247).
                    # The key stays the host's name -- host_vars and --limit
                    # patterns hang on it, and two VMs may share a hostname.
                    alias = ssh_alias(cname, vm_name, vm_info or {})
                    connect = {} if alias == host_key else {'ansible_host': alias}
                    # per host, not `[defaults] host_key_checking = False`:
                    # that setting makes Ansible pass StrictHostKeyChecking=no
                    # on the command line for *every* target, which overrides
                    # whatever ssh_config says, so an unrelated inventory run
                    # with this ansible.cfg lost verification too (#164 CL-S1).
                    # A boxman VM still needs the relaxation -- its host key
                    # changes under a reused IP.
                    #
                    # The host-key-specific variable, not ansible_ssh_common_args:
                    # that one owns *all* common ssh arguments and inventory vars
                    # outrank the command line, so setting it here would discard
                    # a user's own --ssh-common-args (a ProxyJump, say). This one
                    # only makes the ssh plugin add -o StrictHostKeyChecking=no,
                    # which is exactly what the blanket setting used to do.
                    # A Windows guest's sshd starts PowerShell (the setup
                    # script makes it the default shell), and Ansible has to
                    # know: its POSIX shell plugin would send it sh. The
                    # connection stays ssh, the default, so no
                    # ansible_connection is set: that is what tells a
                    # container from a VM below.
                    shell = ({'ansible_shell_type': 'powershell'}
                             if self.is_windows(vm_info) else {})
                    all_hosts.append((cname, vm_name, host_key, {
                        **connect,
                        'ansible_host_key_checking': False,
                        **shell,
                    }))

        # A VM's boxman_alias is its node<N> ssh_config alias (#247). A
        # container has none: it carries on the count after the VMs, padded
        # to the project's host count as it always was.
        alias_of = dict(self._node_aliases())
        pad_width = len(str(len(all_hosts) - 1)) if len(all_hosts) > 1 else 1
        for (c, n, _hk, ev) in all_hosts:
            if ev.get('ansible_connection'):
                alias_of[(c, n)] = f"node{str(len(alias_of)).zfill(pad_width)}"

        # --- env.sh (workspace-level) --- GATEWAYHOST is the first libvirt VM
        # (the `boxman ssh` default target); a dc-only project leaves it empty
        # since containers are reached with `boxman exec`, not ssh.
        if all_hosts and not self._holds(ws_files, env_sh_key, workspace_path):
            # a libvirt VM is one Ansible reaches over ssh -- an empty extra-vars
            # dict used to be the tell, until VM rows started carrying their own
            # host-key options, so the connection plugin is asked instead.
            # It is named by its ssh_config alias, which `boxman ssh` hands
            # to `ssh -F ssh_config` (#247). A VM whose every adapter is on
            # a mode: isolated network has no entry there, so the first VM
            # the host can reach is taken; the first VM when none can be.
            vms = [(c, n, ev.get('ansible_host', hk))
                   for (c, n, hk, ev) in all_hosts
                   if not ev.get('ansible_connection')]
            reachable = [alias for (c, n, alias) in vms
                         if not self._no_route_from_the_host(
                             c, (clusters[c].get('vms') or {}).get(n))]
            first_vm = next(iter(reachable or [alias for (_c, _n, alias) in vms]), '')
            inv_val = custom_inventory if custom_inventory else 'inventory'
            cfg_val = custom_ansible_config if custom_ansible_config else 'ansible.cfg'
            # who sources it in their own shell: from where (run and ssh
            # make the paths absolute themselves); a comment, so a kept file
            # without it is not stale
            ws_abs = os.path.abspath(os.path.expanduser(workspace_path or '.'))
            ws_files[env_sh_key] = (
                f"# boxman: the relative paths below are under {ws_abs}: "
                f"source this file there\n"
                f"export INVENTORY={inv_val}\n"
                f"export SSH_CONFIG=ssh_config\n"
                f"export GATEWAYHOST={first_vm}\n"
                f"export ANSIBLE_CONFIG={cfg_val}\n"
                f"export ANSIBLE_INVENTORY=\"$INVENTORY\"\n"
                f"export ANSIBLE_SSH_ARGS=\"-F $SSH_CONFIG\"\n"
            )

        # Combined workspace inventory (every cluster's hosts). Kept for
        # project-wide ops and `boxman ssh <alias>` resolution. NOTE: because
        # it merges all clusters under all.hosts, an Ansible consumer that
        # iterates groups['all'] would see every cluster — which is why each
        # cluster also gets its own scoped inventory below.
        if all_hosts and not self._holds(ws_files, inventory_key,
                                         workspace_path):
            host_aliases = [(hk, alias_of[(c, n)]) for (c, n, hk, _ev) in all_hosts]
            cluster_groups: dict[str, list[str]] = {}
            host_extra: dict[str, dict] = {}
            for (c, _n, hk, ev) in all_hosts:
                cluster_groups.setdefault(c, []).append(hk)
                if ev:
                    host_extra[hk] = ev
            ws_files[inventory_key] = self._render_inventory(
                host_aliases, cluster_groups, host_extra)

        # Per-cluster inventory (only that cluster's hosts). This is what a
        # `run --cluster <name>` consumes (load_workspace_env repoints
        # INVENTORY/ANSIBLE_INVENTORY at the cluster's `inventory:`), so
        # groups['all'] never spans clusters. Written under the cluster's own
        # inventory dir: `cluster.inventory` if set, else <workdir>/inventory.
        ws_path_abs = (os.path.abspath(os.path.expanduser(workspace_path))
                       if workspace_path else os.path.abspath('.'))
        combined_inv_abs = os.path.abspath(
            os.path.join(ws_path_abs, inventory_key))
        for cluster_name, cluster in clusters.items():
            cluster_hosts = [
                (n, hk, ev) for (c, n, hk, ev) in all_hosts if c == cluster_name
            ]
            if not cluster_hosts or 'workdir' not in cluster:
                continue
            workdir_abs = os.path.abspath(os.path.expanduser(cluster['workdir']))
            cluster_inv_key = self._cluster_inventory_key(cluster)
            cluster_inv_abs = os.path.abspath(
                os.path.join(workdir_abs, cluster_inv_key))

            # Guard: if this cluster's inventory resolves to the same file as
            # the combined workspace inventory (e.g. cluster.workdir ==
            # workspace.path), writing it would clobber the combined file that
            # `boxman ssh <alias>` relies on. Skip it and leave the combined
            # one intact rather than silently overwriting it.
            if cluster_inv_abs == combined_inv_abs:
                self.logger.warning(
                    f"cluster '{cluster_name}' inventory resolves to the "
                    f"combined workspace inventory ({combined_inv_abs}); "
                    f"skipping its per-cluster inventory to avoid overwriting "
                    f"it. Give the cluster a distinct workdir or `inventory:` "
                    f"to isolate it.")
                continue

            # Auto-wire `cluster.inventory` (default <workdir>/inventory) so
            # `run --cluster <name>` repoints at this tree without the user
            # having to declare it; load_workspace_env resolves the relative
            # value against the cluster workdir.
            cluster.setdefault('inventory', 'inventory')

            cluster_files = cluster.setdefault('files', {})
            if self._holds(cluster_files, cluster_inv_key, cluster['workdir']):
                continue
            host_aliases = [
                (hk, alias_of[(cluster_name, n)])
                for (n, hk, _ev) in cluster_hosts
            ]
            host_extra = {hk: ev for (n, hk, ev) in cluster_hosts if ev}
            cluster_files[cluster_inv_key] = self._render_inventory(
                host_aliases,
                {cluster_name: [hk for (_n, hk, _ev) in cluster_hosts]},
                host_extra,
            )

        # --- ansible.cfg (workspace-level) ---
        if not self._holds(ws_files, ansible_cfg_key, workspace_path):
            ws_files[ansible_cfg_key] = (
                "[defaults]\n"
                "poll_interval = 5\n"
                "callbacks_enabled = timer\n"
                "forks = 10\n"
                "nocows = 1\n"
                "timeout = 30\n"
                "interpreter_python = auto_silent\n"
                "gathering = smart\n"
                "fact_caching = jsonfile\n"
                f"fact_caching_connection = {workspace_path}/.ansible_facts\n"
                "fact_caching_timeout = 86400\n"
                "\n"
                "[ssh_connection]\n"
                "pipelining = True\n"
                "ssh_args = -o ControlMaster=auto -o ControlPersist=60s\n"
                "control_path = /tmp/ansible-ssh-%%h-%%p-%%r\n"
            )

        # the user's own files are never one boxman writes
        written = {os.path.abspath(files_key_path(key, root))
                   for root, files in [(workspace_path, ws_files)] + [
                       (c.get('workdir', ''), c.get('files') or {})
                       for c in clusters.values()]
                   for key in files}
        for path in self._extra_env_paths():
            if path in written:
                raise ConfigError(
                    f"workspace.extra_env_files: {path} is a file boxman "
                    f"writes (a files: entry, or its env file, ansible.cfg "
                    f"or inventory); list a file of your own")

        # the answer ISO of an unattended Windows install lives in its
        # cluster's workdir, resolved above
        self.add_answer_cdroms()

    def prepare_runtime_workdirs(self, workdirs) -> None:
        """
        Pre-create each bind-mount directory on the host as the current user.

        Without this, ``docker compose up`` creates a missing host directory
        as root when it sets up the bind mount, and subsequent host-side
        writes (env.sh, ssh_config, …) fail with ``PermissionError``. If the
        directory already exists as root from an earlier failed run, its
        ownership is repaired.

        The foreign-entry sweep is deliberately disabled here. This runs for
        **every** docker-runtime command, across every cluster and template
        workdir — including ones holding live VM disks, which are root-owned
        under that runtime because the container execs as root with
        ``dynamic_ownership = 0``. Letting the sweep touch their contents on
        this pass is what made a second boxman command (``ps`` included)
        delete a running cluster's disks. All this pass needs is a directory
        that exists and is writable.

        Failures are logged, not raised: this is best-effort preparation and
        the command that follows reports its own errors.

        Args:
            workdirs: Directories to pre-create.
        """
        for workdir in workdirs:
            self.logger.info(f"runtime workdir: {workdir}")
            try:
                self._ensure_writable_dir(workdir, sweep_foreign=False)
            except Exception as exc:
                self.logger.warning(f"could not prepare {workdir}: {exc}")

    def collect_workdirs(self) -> list:
        """
        Return the absolute paths of every workdir referenced by the project
        config: ``workspace.path`` (if set), one per cluster, plus one per
        template (falling back to the shared default ``~/boxman-templates``
        when a template doesn't set its own ``workdir``).

        The list is de-duplicated and path-expanded; callers use it to
        bind-mount host directories into the runtime container and to
        enforce runtime/workdir sentinel checks.
        """
        dirs: set = set()
        config = self.config or {}

        ws_path = (config.get('workspace') or {}).get('path')
        if ws_path:
            dirs.add(os.path.abspath(os.path.expanduser(ws_path)))

        for cluster in (config.get('clusters') or {}).values():
            wd = cluster.get('workdir')
            if wd:
                dirs.add(os.path.abspath(os.path.expanduser(wd)))

        templates = config.get('templates') or {}
        if templates:
            default_tpl_wd = os.path.abspath(
                os.path.expanduser('~/boxman-templates'))
            for tpl in templates.values():
                wd = tpl.get('workdir')
                if wd:
                    dirs.add(os.path.abspath(os.path.expanduser(wd)))
                else:
                    dirs.add(default_tpl_wd)

        return sorted(dirs)

    #: Filename of the marker written inside every workdir to record which
    #: runtime most recently provisioned it. Used to detect cross-runtime
    #: reuse (e.g. a workdir first used with 'local' then re-used with
    #: 'docker-compose') and prompt the user to switch to a separate path.
    RUNTIME_SENTINEL_FILENAME = '.boxman-runtime'

    @staticmethod
    def _canonical_runtime_name(name: str | None) -> str | None:
        """
        Normalise runtime names so ``docker``, ``docker-compose`` and
        any historical variant collapse to a single canonical form used
        for sentinel comparisons. Without this, a sentinel written as
        ``docker`` (the CLI flag) would be seen as mismatching against
        the internal runtime instance name ``docker-compose``.
        """
        if not name:
            return name
        n = name.strip().lower()
        if n in ('docker', 'docker-compose'):
            return 'docker-compose'
        return n

    def _read_runtime_sentinel(self, path: str) -> str | None:
        """Return the runtime name recorded in *path*'s sentinel, or None."""
        sentinel = os.path.join(path, self.RUNTIME_SENTINEL_FILENAME)
        try:
            with open(sentinel) as fobj:
                return fobj.read().strip() or None
        except OSError:
            return None

    def _write_runtime_sentinel(self, path: str, runtime: str) -> None:
        """
        Record that *path* is owned by *runtime* by writing a
        ``.boxman-runtime`` marker. Failures are non-fatal: the worst case
        is that the user sees the collision prompt again on the next run.
        """
        if not path or not os.path.isdir(path):
            return
        sentinel = os.path.join(path, self.RUNTIME_SENTINEL_FILENAME)
        try:
            with open(sentinel, 'w') as fobj:
                fobj.write(f"{runtime.strip()}\n")
        except OSError as exc:
            self.logger.debug(f"could not write {sentinel}: {exc}")

    @staticmethod
    def _runtime_suffix_for(runtime: str) -> str:
        """Return the suffix appended to a suggested path, e.g.
        'docker-runtime' for a docker-compose runtime."""
        base = runtime.split('-')[0]  # 'docker-compose' -> 'docker'
        return f"{base}-runtime"

    def _prompt_workdir_runtime_collision(
        self, path: str, runtime: str
    ) -> str:
        """
        If *path* already exists on disk and was last used by a different
        runtime, interactively prompt the user to switch to a
        runtime-specific alternative like ``<path>-docker-runtime``.

        Returns the path to use for this session (either *path* unchanged
        or the suggested alternative). The user's choice is not persisted
        to ``conf.yml``; a hint is logged so they can update it manually.
        """
        if not path:
            return path
        expanded = os.path.abspath(os.path.expanduser(path))

        if not os.path.isdir(expanded):
            return path

        # a dir that contains only our sentinel (or is empty) cannot
        # conflict — skip the prompt.
        try:
            entries = [
                e for e in os.listdir(expanded)
                if e != self.RUNTIME_SENTINEL_FILENAME
            ]
        except OSError:
            return path

        previous = self._read_runtime_sentinel(expanded)
        if (self._canonical_runtime_name(previous)
                == self._canonical_runtime_name(runtime)):
            return path
        if not entries and previous is None:
            return path

        suggested = f"{expanded.rstrip(os.sep)}-" \
                    f"{self._runtime_suffix_for(runtime)}"

        print()
        print(
            f"workdir '{expanded}' was last used with runtime "
            f"'{previous or 'unknown'}' (current runtime: '{runtime}')."
        )
        print(
            "Mixing artifacts across runtimes can cause confusing "
            "failures (paths baked into ansible.cfg, ssh_config, etc.)."
        )
        try:
            answer = input(
                f"Use a runtime-specific path "
                f"'{suggested}' for this run? [y/N]: "
            ).strip().lower()
        except EOFError:
            answer = ''

        if answer in ('y', 'yes'):
            self.logger.info(
                f"hint: update conf.yml to use '{suggested}' to persist "
                f"this choice across runs"
            )
            return suggested

        self.logger.warning(
            f"continuing with '{expanded}' despite runtime mismatch "
            f"(previous: '{previous or 'unknown'}', current: '{runtime}')"
        )
        return path

    def reconcile_workdirs_with_runtime(self, runtime_name: str) -> None:
        """
        For each workdir referenced by the project config
        (``workspace.path``, per-cluster ``workdir``, per-template
        ``workdir``), detect cross-runtime collisions and rewrite the
        path in-memory when the user accepts a suffixed alternative.

        No-op for the ``local`` runtime — it is the historical default
        and doesn't need to be quarantined away from a user's existing
        layouts.
        """
        if runtime_name == 'local':
            return

        config = self.config or {}
        workspace = config.setdefault('workspace', {})
        old_ws_path = workspace.get('path')

        if old_ws_path:
            old_abs = os.path.abspath(os.path.expanduser(old_ws_path))
            new_path = self._prompt_workdir_runtime_collision(
                old_abs, runtime_name)
            new_abs = os.path.abspath(os.path.expanduser(new_path))
            if new_abs != old_abs:
                workspace['path'] = new_abs
                # Migrate cluster workdirs that live underneath the old
                # workspace path so they track the rewritten root.
                for cluster in (config.get('clusters') or {}).values():
                    wd = cluster.get('workdir')
                    if not wd:
                        continue
                    wd_abs = os.path.abspath(os.path.expanduser(wd))
                    if wd_abs == old_abs:
                        cluster['workdir'] = new_abs
                    elif wd_abs.startswith(old_abs + os.sep):
                        cluster['workdir'] = (
                            new_abs + wd_abs[len(old_abs):]
                        )

        # Clusters whose workdir is explicitly set outside of
        # workspace.path still need an individual collision check.
        for cluster in (config.get('clusters') or {}).values():
            wd = cluster.get('workdir')
            if not wd:
                continue
            wd_abs = os.path.abspath(os.path.expanduser(wd))
            new_path = self._prompt_workdir_runtime_collision(
                wd_abs, runtime_name)
            new_abs = os.path.abspath(os.path.expanduser(new_path))
            if new_abs != wd_abs:
                cluster['workdir'] = new_abs

        for tpl in (config.get('templates') or {}).values():
            wd = tpl.get('workdir') or '~/boxman-templates'
            wd_abs = os.path.abspath(os.path.expanduser(wd))
            new_path = self._prompt_workdir_runtime_collision(
                wd_abs, runtime_name)
            new_abs = os.path.abspath(os.path.expanduser(new_path))
            if new_abs != wd_abs:
                tpl['workdir'] = new_abs

    @staticmethod
    def _holds(files: dict, key: str, root: str | None) -> bool:
        """
        Whether *files* has an entry for boxman's generated *key* already:
        the key, or the user's override of it spelled otherwise
        (``./inventory/01-hosts.yml``), matched by the path it resolves to
        (:func:`~boxman.utils.env_loader.files_key_path`). That one takes
        *key*'s spelling, so one file is written, the user's, and it is kept
        and exempt as boxman's own key is.
        """
        if key in files:
            return True
        path = files_key_path(key, root)
        for other in list(files):
            if files_key_path(str(other), root) == path:
                files[key] = files.pop(other)
                return True
        return False

    def _generated_keys(self) -> tuple[str, str, str]:
        """
        The ``workspace.files`` keys of the env file, ``ansible.cfg`` and the
        combined inventory boxman generates: where ``env_file``,
        ``ansible_config`` and ``inventory`` say (:func:`workspace_file_path`,
        where ``ssh`` and ``run`` read ``env_file`` too; absolute, so
        :func:`~boxman.utils.env_loader.files_key_path` returns the key), else
        under ``workspace.path``.
        """
        workspace = self.config.get('workspace', {})
        path = workspace.get('path', '')

        def key(name: str, default: str) -> str:
            custom = workspace.get(name)
            return workspace_file_path(custom, path) if custom and path else default

        return (key('env_file', 'env.sh'), key('ansible_config', 'ansible.cfg'),
                os.path.join(key('inventory', 'inventory'), '01-hosts.yml'))

    def _extra_env_paths(self) -> list[str]:
        """Where each of ``workspace.extra_env_files`` is: the user's own
        files, which ``ssh`` and ``run`` source and boxman never writes or
        removes.

        Raises:
            ConfigError: If it is not a list of paths.
        """
        workspace = self.config.get('workspace') or {}
        extra = workspace.get('extra_env_files')
        if extra is not None and not (isinstance(extra, list) and all(
                isinstance(path, str) for path in extra)):
            raise ConfigError(f"workspace.extra_env_files: expected a list of "
                              f"file paths, got {extra!r}")
        return [workspace_file_path(path, workspace.get('path'))
                for path in extra or []]

    def validate_cluster_workdirs(self) -> None:
        """
        ``provision``'s, ``up``'s and ``update``'s first check, before
        anything is made: every cluster has a ``workdir``, its own or one
        under ``workspace.path``. One without ended in a ``KeyError``.

        Raises:
            ConfigError: naming the cluster.
        """
        for name, cluster in (self.config.get('clusters') or {}).items():
            if not cluster.get('workdir'):
                raise ConfigError(
                    f"clusters.{name} has no workdir: set its workdir, or "
                    f"workspace.path for one under it")

    def validate_files_keys(self) -> None:
        """
        ``provision``'s, ``up``'s and ``update``'s check, before anything is
        made: each ``files:`` key is a path under its root, ``workspace.path``
        or the cluster's ``workdir``
        (:func:`~boxman.utils.env_loader.files_key_path`). A key starting
        with ``~`` or ``$`` (expanded nowhere in a key), or out
        of the root, is refused. Boxman's own keys (:meth:`_generated_keys`,
        a cluster's inventory), absolute when they say so, are exempt, and
        so is the user's override of one: added by now, they are matched by
        the key itself. A key with no root to go under (``workspace.files``
        with no ``workspace.path``) was never written, and is refused too.

        Raises:
            ConfigError: naming the key, its root and the rule.
        """
        workspace = self.config.get('workspace') or {}
        places = [('workspace.files', 'workspace.path', workspace.get('path'),
                   workspace.get('files') or {}, set(self._generated_keys()))]
        places += [(f"clusters.{name}.files", "the cluster's workdir",
                    c.get('workdir'), c.get('files') or {},
                    {self._cluster_inventory_key(c)})
                   for name, c in (self.config.get('clusters') or {}).items()]
        for owner, where, root, files, own in places:
            top = os.path.abspath(os.path.expanduser(root or '.'))
            for key in files:
                if key in own:
                    continue
                if not root:
                    raise ConfigError(
                        f"{owner}: {key!r} needs {where}, the folder it is "
                        f"written under: set one")
                path = os.path.abspath(files_key_path(str(key), root))
                if (str(key).startswith(('~', '$')) or path == top
                        or os.path.commonpath([path, top]) != top):
                    raise ConfigError(
                        f"{owner}: {key!r} is not a path under {where} "
                        f"({top}): a files: key is relative to it, with no "
                        f"~, $ or .. out of it")

    def validate_workspace_files(self) -> None:
        """
        ``provision``'s check, before anything is made: each workspace and
        cluster file it writes can be written where its key puts it
        (:func:`~boxman.utils.io.unwritable`). One that could not used to end
        ``provision`` in a traceback, the project registered in the cache.

        Raises:
            ProvisionError: naming the key, the path and why.
        """
        from boxman.utils.io import unwritable
        workspace = self.config.get('workspace', {})
        names = dict(zip(self._generated_keys(),
                         ('env_file', 'ansible_config', 'inventory'),
                         strict=True))
        places = ([(workspace['path'], workspace.get('files') or {}, None)]
                  if workspace.get('path') else [])
        places += [(c['workdir'], c.get('files') or {}, name)
                   for name, c in self.config['clusters'].items()
                   if c.get('workdir')]
        for root, files, cluster in places:
            for key in files:
                path = files_key_path(key, root)
                if not (why := unwritable(path)):
                    continue
                if cluster:
                    owner = f"clusters.{cluster}.files"
                elif key not in names:
                    owner = 'workspace.files'
                else:
                    owner = ('workspace.' + names[key]
                             if workspace.get(names[key]) else 'workspace.path')
                raise ProvisionError(f"{owner}: cannot write {path}: {why}")

    def provision_files(self, missing_only: bool = False) -> None:
        """
        Provision files specified in the cluster and workspace configuration;
        with *missing_only*, only those that are not there, and no runtime
        sentinel (up on a project already there).
        """
        # workspace-level files (e.g. env.sh) → written to workspace.path;
        # an env file or ansible config already there is kept, whatever its
        # name
        workspace = self.config.get('workspace', {})
        workspace_path = workspace.get('path', '')
        if workspace_path:
            if ws_files := workspace.get('files'):
                env_key, cfg_key = self._generated_keys()[:2]
                try:
                    kept = write_files(ws_files, rootdir=workspace_path,
                                       keep=(env_key, cfg_key),
                                       missing_only=missing_only)
                except OSError as exc:
                    # what validate_workspace_files() could not foresee
                    raise ProvisionError(
                        f"workspace.path: cannot write {exc.filename}: "
                        f"{exc.strerror or exc}") from exc
                if env_key in kept:
                    self._warn_if_stale(
                        files_key_path(env_key, workspace_path),
                        ws_files[env_key])
            if not missing_only:
                self._write_runtime_sentinel(
                    os.path.abspath(os.path.expanduser(workspace_path)),
                    self._runtime_name,
                )

        # cluster-level files → written to cluster workdir
        clusters = self.config['clusters']
        for _cluster_name, cluster in clusters.items():
            if files := cluster.get('files'):
                try:
                    write_files(files, rootdir=cluster['workdir'],
                                missing_only=missing_only)
                except OSError as exc:
                    raise ProvisionError(
                        f"clusters.{_cluster_name}.files: cannot write "
                        f"{exc.filename}: {exc.strerror or exc}") from exc
            wd = cluster.get('workdir')
            if wd and not missing_only:
                self._write_runtime_sentinel(
                    os.path.abspath(os.path.expanduser(wd)),
                    self._runtime_name,
                )

    def _warn_if_stale(self, path: str, content: str) -> None:
        """
        ``provision`` kept the env file *path*: name, in one warning, each
        variable boxman writes in it (*content*) that the file kept sets to
        another value or not at all, as written, unexpanded.
        """
        try:
            with open(path) as fobj:
                have = shell_assignments(fobj.read())
        except OSError:
            return
        want = shell_assignments(content)
        if stale := [name for name in want if have.get(name) != want[name]]:
            self.logger.warning(
                f"kept the env file {path}, but it differs from what boxman "
                f"would write now in {', '.join(stale)}: delete it and run "
                f"'boxman up' to have it written again")

    def write_missing_files(self) -> None:
        """
        ``up`` on a project already there: write each workspace and cluster
        file (the env file, ``ansible.cfg``, the inventories, the declared
        ``files:``) that is missing, and leave every one there as it is. Not
        the key pair, which the VMs trust: one missing is named in a warning,
        which points at ``update``, the verb that makes a new one and adds it
        to the VMs.
        """
        self.provision_files(missing_only=True)
        ws_path = self.config.get('workspace', {}).get('path', '')
        for key in sorted({workspace_file_path(
                cluster.get('admin_key_name', 'id_ed25519_boxman'),
                ws_path or cluster['workdir'])
                for cluster in self._vm_clusters.values()}):
            if not os.path.exists(key):
                self.logger.warning(
                    f"the ssh key pair {key} is missing; restore it, or run "
                    f"'boxman update' to make a new one and add it to the VMs")

    def deprovision_files(self, scan=None) -> None:
        """
        Remove files and directories created during provisioning.

        This includes:
        - Files listed under workspace.files and cluster.files
        - Generated SSH keys and ssh_config
        - Cluster workdirs (if empty after cleanup)

        *scan* is ``destroy``'s in-use scan (``_scan_workspace``): a file
        inside the workspace it walked is left to the workspace removal,
        which spares what another domain uses, and a file outside it that
        another domain uses — or whose identity cannot be read — is kept
        and named in a warning (#221 review R3). A directory holding a
        file kept is never empty, so it stays too.

        Not every generated file comes through here: a docker-compose
        cluster's generated ``docker-compose.yml`` is removed at step 2b of
        ``destroy``, with the cluster (the compose provider's
        ``destroy_cluster``), before the in-use scan runs, so the scan
        never decides it.
        """
        workspace = self.config.get('workspace', {})
        workspace_path = workspace.get('path', '')

        # Remove files listed in workspace.files
        if workspace_path:
            if ws_files := workspace.get('files'):
                self._remove_files(ws_files, rootdir=workspace_path,
                                   scan=scan)

        clusters = self.config['clusters']
        for _cluster_name, cluster in clusters.items():
            base_path = workspace_path or cluster.get('workdir', '')
            base_path = os.path.expanduser(base_path)

            # Remove files listed in cluster.files
            if files := cluster.get('files'):
                self._remove_files(files, rootdir=cluster['workdir'],
                                   scan=scan)

            # Remove generated SSH keys, where ssh-keygen was asked to
            # write them (workspace_file_path(), as ssh_config below)
            admin_key = workspace_file_path(
                cluster.get('admin_key_name', 'id_ed25519_boxman'), base_path)
            ssh_key_files = {admin_key: "", f"{admin_key}.pub": ""}
            self._remove_files(ssh_key_files, rootdir=base_path, scan=scan)

            # Remove generated ssh_config
            ssh_config = workspace_file_path(
                cluster.get('ssh_config', 'ssh_config'), base_path)
            self._remove_files({ssh_config: ""}, rootdir=base_path, scan=scan)

            # Remove cluster workdir if empty
            cluster_workdir = os.path.expanduser(cluster.get('workdir', ''))
            if cluster_workdir and os.path.isdir(cluster_workdir):
                try:
                    os.rmdir(cluster_workdir)
                    log.info(f'removed empty directory {cluster_workdir}')
                except OSError:
                    pass

        for warning in self._name_files_left_by_split():
            self.logger.warning(warning)

    @staticmethod
    def _spared(fpath: str, scan) -> bool:
        """
        Whether generated file *fpath* stays for ``destroy``'s in-use *scan*
        (``(in_use, tree)``): it is in the workspace walked, whose removal
        decides it; or another domain uses it, or whether one does cannot
        be told — both named in a warning.
        """
        in_use, tree = scan
        if tree is not None and tree.holds(fpath):
            return True
        try:
            target = identity(os.stat(fpath))
        except FileNotFoundError:
            return False
        except OSError as exc:
            log.warning(f"left {fpath} in place: whether another domain uses "
                        f"it could not be told ({exc.strerror})")
            return True
        why = in_use.why_kept(fpath, target)
        if why:
            log.warning(f"left {fpath} in place: {why}")
            return True
        return False

    @staticmethod
    def _remove_files(files: dict[str, str], rootdir: str = None,
                      scan=None) -> None:
        """
        Remove each of *files* (``files:`` keys, under *rootdir*), then
        each directory they leave empty that is strictly inside *rootdir*.
        A file elsewhere (an absolute key, one through ``..``) is removed,
        but its directories are left: boxman does not know it made them.
        *rootdir* itself is not removed here, and with no *rootdir* no
        directory is.
        """
        # resolved, so that no symlink is followed out of rootdir
        root = os.path.realpath(os.path.expanduser(rootdir)) if rootdir else None

        def inside(dirpath: str) -> bool:
            real = os.path.realpath(dirpath)
            return real != root and os.path.commonpath([real, root]) == root

        candidate_dirs: set = set()
        for _fpath in files:
            fpath = files_key_path(_fpath, rootdir)
            if scan is not None and WorkspaceMixin._spared(fpath, scan):
                pass
            elif os.path.exists(fpath):
                os.remove(fpath)
                log.info(f'removed file {fpath}')
            # Collect the ancestor directories strictly inside rootdir, even
            # if the file was already gone — the dirs may still be empty.
            dirpath = os.path.dirname(fpath)
            while root and dirpath and inside(dirpath):
                candidate_dirs.add(dirpath)
                dirpath = os.path.dirname(dirpath)

        # Remove empty directories (deepest first)
        for dirpath in sorted(candidate_dirs, key=len, reverse=True):
            try:
                os.rmdir(dirpath)
                log.info(f'removed empty directory {dirpath}')
            except OSError:
                pass
