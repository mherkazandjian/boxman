"""Snapshot and storage flows for BoxmanManager."""

import errno
import json
import os
import stat
import time

from boxman import log
from boxman.exceptions import ConfigError, SnapshotError, SnapshotRecoveryError
from boxman.providers import provider_spec
from boxman.runtime import DEFAULT_RUNTIME, shares_host_filesystem


def _dirs_made_for(path: str) -> tuple[tuple[int, int], tuple[str, ...]]:
    """
    Where ``os.makedirs(path)`` would start creating, and what: the identity
    of the deepest ancestor of *path* that exists — ``(st_dev, st_ino)``,
    links followed by the filesystem, so another name of that directory (a
    symlink, a bind mount) is the same one — and the names below it,
    outermost first; none when *path* exists.

    Raises:
        OSError: an ancestor cannot be looked up for a reason other than
            being missing; or a missing part is a dangling symlink, whose
            target ``makedirs`` would create under another name, or is
            ``.`` or ``..`` — where either leads is left to how ``makedirs``
            folds it.
    """
    missing: list[str] = []
    head = path
    while True:
        try:
            st = os.stat(head or os.curdir)
            break
        except FileNotFoundError:
            if head and os.path.islink(head):
                raise OSError(errno.ENOENT, "a dangling symlink is on the "
                                            "way", head) from None
            parent, name = os.path.split(head)
            if parent == head:
                raise
            if name:
                missing.append(name)
            head = parent
    if any(name in (os.curdir, os.pardir) for name in missing):
        raise OSError(errno.EINVAL, "'.' or '..' below a directory that does "
                                    "not exist yet", path)
    return (st.st_dev, st.st_ino), tuple(reversed(missing))


def _searched_on_the_way(path: str) -> list[str]:
    """
    Every directory the kernel searches to resolve *path*, each named by a
    path that reaches it: the one each component is looked up in — a ``..``
    as much as a name, through every symlink on the way and the components
    of its target — and the directory *path* names.

    Raises:
        OSError: a symlink cannot be read, or there are too many on the way.
    """
    searched: list[str] = []
    links = 0

    def walk(current: str, spelled: str) -> str:
        nonlocal links
        for name in spelled.split(os.sep):
            if name in ('', os.curdir):
                continue
            searched.append(current)
            step = os.path.join(current, name)
            if name != os.pardir and os.path.islink(step):
                links += 1
                if links > 40:
                    raise OSError(errno.ELOOP, "too many symlinks on the way",
                                  path)
                target = os.readlink(step)
                step = walk(os.sep if os.path.isabs(target) else current,
                            target)
            current = step
        return current

    searched.append(walk(os.sep if os.path.isabs(path) else os.curdir, path))
    return searched


def _search_through(path: str, identities: set[tuple[int, int]],
                    ) -> list[tuple[str, tuple[int, int], int, int]]:
    """
    Give search permission, to everyone, to each directory resolving *path*
    searches (:func:`_searched_on_the_way`) that is one of *identities* —
    told by ``(st_dev, st_ino)``: ``memory/../disk`` searches ``memory``,
    which no walk up from ``disk`` meets.

    Returns:
        ``(directory, identity, mode before, mode after)`` for each one
        whose mode it changed.

    Raises:
        OSError: one cannot be looked up or changed.
    """
    changed = []
    for directory in _searched_on_the_way(path):
        st = os.stat(directory)
        identity = (st.st_dev, st.st_ino)
        before = stat.S_IMODE(st.st_mode)
        if identity in identities and before | 0o111 != before:
            os.chmod(directory, before | 0o111)
            changed.append((directory, identity, before, before | 0o111))
    return changed


def _lists_not_read(reasons: list[str]) -> SnapshotError:
    """
    The error a verb that reads the VMs' snapshots ends with, once it has
    done, or printed, what it could: each of *reasons* (a VM or a file, and
    what virsh or zstd said) once, all on one line, as virsh's own can take
    several.
    """
    return SnapshotError("; ".join(dict.fromkeys(
        " ".join(reason.split()) for reason in reasons)))


class SnapshotsMixin:

    ### snapshot directories ####
    def cluster_memory_snapshot_dir(self, cluster_name: str) -> str:
        """
        Where ``snapshot take`` writes the memory images of *cluster_name*'s
        VMs: its ``memory_snapshot_dir`` -- ``~`` expanded, and otherwise as
        written: ``..`` after a symlink is the parent of where the symlink
        points, which only the filesystem can tell -- else its ``workdir``,
        in the one spelling the config load gave it (``workspace_file_path``
        with no root, #294 finding 4). A boxman before that wrote them to the
        workdir as written; a teardown looks there too
        (``_split_workdirs``).

        Only the memory images (``<vm>_snapshot_<name>.raw``, and the
        ``.raw.zst`` that compression leaves) go there. A disk snapshot is
        an overlay libvirt names after its disk, created beside it or in the
        ``disk_snapshot_dir`` (:meth:`cluster_disk_snapshot_dir`), and the
        newest overlay is the disk the guest writes to.

        Raises:
            ConfigError: the ``memory_snapshot_dir`` it sets is not usable
                (:meth:`_configured_memory_snapshot_dir`).
        """
        configured = self._configured_memory_snapshot_dir(cluster_name)
        if configured is not None:
            return configured
        cluster = self.config['clusters'][cluster_name]
        return os.path.expanduser(cluster['workdir'])

    def cluster_disk_snapshot_dir(self, cluster_name: str) -> str | None:
        """
        Where ``snapshot take`` creates the disk overlays of *cluster_name*'s
        VMs: its ``disk_snapshot_dir`` — ``~`` expanded and otherwise as
        written, like :meth:`cluster_memory_snapshot_dir` — or ``None``,
        beside each disk, where libvirt puts them by default.

        After a take the newest overlay is the disk the guest writes to, so
        the directory holds live VM disks, not backups.

        Raises:
            ConfigError: the ``disk_snapshot_dir`` it sets is not usable
                (:meth:`_configured_snapshot_dir`).
        """
        return self._configured_snapshot_dir(
            cluster_name, 'disk_snapshot_dir',
            unset_means="the overlays are created beside their disks")

    def _configured_memory_snapshot_dir(self, cluster_name: str) -> str | None:
        """:meth:`_configured_snapshot_dir` of ``memory_snapshot_dir``."""
        return self._configured_snapshot_dir(
            cluster_name, 'memory_snapshot_dir',
            unset_means="the memory images go to the cluster workdir")

    def _configured_snapshot_dir(self, cluster_name: str, key: str,
                                 unset_means: str) -> str | None:
        """
        The snapshot directory *cluster_name* sets as *key*
        (:meth:`_snapshot_dir_as_set`), for a verb that takes snapshots, or
        makes VMs that will have them.

        Raises:
            ConfigError: its value is not usable, or it is set under a
                container runtime, which bind-mounts the workspace and the
                workdirs into the libvirt container but not this directory —
                the refusal says what leaving it unset does (*unset_means*).
        """
        path = self._snapshot_dir_as_set(cluster_name, key)
        if path is not None and not self._sees_snapshot_dirs():
            raise ConfigError(
                f"clusters.{cluster_name}.{key} is not supported under the "
                f"'{self._runtime_name}' runtime, whose libvirt container "
                f"does not see that directory; use the local runtime, or "
                f"leave it unset so {unset_means}")
        return path

    def _sees_snapshot_dirs(self) -> bool:
        """Whether libvirt, where the runtime has it, sees the directories
        ``memory_snapshot_dir`` and ``disk_snapshot_dir`` name on this
        host."""
        return shares_host_filesystem(
            getattr(self, '_runtime_name', None) or DEFAULT_RUNTIME)

    def _snapshot_dir_as_set(self, cluster_name: str, key: str) -> str | None:
        """
        The snapshot directory *cluster_name* sets as *key*
        (``memory_snapshot_dir``, ``disk_snapshot_dir``), ``~`` expanded and
        otherwise as written (:meth:`cluster_memory_snapshot_dir`), under any
        runtime; ``None`` when it sets none. Its ``workdir`` is not looked
        at: a cluster may have none yet (no ``workspace.path`` to derive one
        from), and that is not this key's to refuse.

        Raises:
            ConfigError: it is set on a docker-compose cluster, is not a
                non-empty string, or is not an absolute path once ``~`` is
                expanded (relative to wherever boxman runs, a teardown run
                from elsewhere would look in another directory than the
                take wrote to).
        """
        cluster = self.config['clusters'][cluster_name]
        if not isinstance(cluster, dict):
            return None
        configured = cluster.get(key)
        if configured is None:
            return None
        where = f"clusters.{cluster_name}.{key}"
        if self._is_compose_cluster(cluster_name):
            raise ConfigError(
                f"{where}: a docker-compose cluster takes no {key} — its "
                f"snapshots are container images")
        if not isinstance(configured, str) or not configured.strip():
            raise ConfigError(
                f"{where} must be a directory path, not {configured!r}")
        path = os.path.expanduser(configured)
        if not os.path.isabs(path):
            raise ConfigError(
                f"{where} must be an absolute path (or start with ~), not "
                f"{configured!r}")
        return path

    def validate_snapshot_dirs(self) -> None:
        """
        Check every cluster's ``memory_snapshot_dir`` and
        ``disk_snapshot_dir`` up front (:meth:`_configured_snapshot_dir`),
        before a command builds anything.

        Raises:
            ConfigError: one of them is not usable.
        """
        clusters = self.config.get('clusters') or {}
        for cluster_name in clusters:
            self._configured_memory_snapshot_dir(cluster_name)
        for cluster_name in clusters:
            self.cluster_disk_snapshot_dir(cluster_name)

    def _cluster_memory_snapshot_dirs(self) -> list[str]:
        """
        The ``memory_snapshot_dir`` of every cluster that sets one, resolved
        (:meth:`_snapshot_dirs_to_look_in`): where a VM teardown also looks
        for the VM's memory images, and the only files it may remove there.

        Raises:
            ConfigError: the value of one of them is not usable.
        """
        return self._snapshot_dirs_to_look_in('memory_snapshot_dir')

    def _cluster_disk_snapshot_dirs(self) -> list[str]:
        """
        The ``disk_snapshot_dir`` of every cluster that sets one, resolved
        (:meth:`_snapshot_dirs_to_look_in`): where a VM teardown also looks
        for the VM's disk overlays.

        Raises:
            ConfigError: the value of one of them is not usable.
        """
        return self._snapshot_dirs_to_look_in('disk_snapshot_dir')

    def _snapshot_dirs_to_look_in(self, key: str) -> list[str]:
        """
        The directories the clusters of VMs set as *key*; none under a
        runtime whose libvirt does not see them. No snapshot is taken into
        one there (:meth:`validate_snapshot_dirs`), so what is in it is no
        VM's of that libvirt, whatever its name says, and a teardown leaves
        it alone (:meth:`_name_snapshot_dirs_not_looked_in`).

        Raises:
            ConfigError: the value of one of them is not usable.
        """
        paths = set(self._vm_snapshot_dirs(key).values())
        return sorted(paths) if self._sees_snapshot_dirs() else []

    def _vm_snapshot_dirs(self, key: str) -> dict[str, str]:
        """
        What each cluster of VMs that sets *key* sets it to, by the cluster's
        name, under any runtime. A docker-compose cluster's is not read: its
        snapshots are images, so a teardown has nothing to look for (the
        verbs that make or snapshot a cluster refuse the key there,
        :meth:`validate_snapshot_dirs`).

        Raises:
            ConfigError: the value of one of them is not usable.
        """
        return {
            cluster_name: self._snapshot_dir_as_set(cluster_name, key)
            for cluster_name, cluster in (self.config.get('clusters')
                                          or {}).items()
            if isinstance(cluster, dict) and cluster.get(key) is not None
            and not self._is_compose_cluster(cluster_name)}

    def _name_snapshot_dirs_not_looked_in(self) -> None:
        """Warn of each snapshot directory a teardown does not look in, as
        the runtime's libvirt does not see it
        (:meth:`_snapshot_dirs_to_look_in`)."""
        if self._sees_snapshot_dirs():
            return
        for key in ('memory_snapshot_dir', 'disk_snapshot_dir'):
            for cluster_name, path in self._vm_snapshot_dirs(key).items():
                self.logger.warning(
                    f"clusters.{cluster_name}.{key}: not looking in {path}, "
                    f"which the libvirt container of the "
                    f"'{self._runtime_name}' runtime does not see: no VM "
                    f"there has a snapshot in it")

    def _ensure_memory_snapshot_dir(self, path: str) -> set[tuple[int, int]]:
        """
        Create *path*, and the directories on the way to it, when it is
        missing — the directory itself ``0700``: a memory image is the
        guest's RAM, and libvirt writes it as root. An existing directory
        is left as it is.

        Returns:
            The identities of the directories it made
            (:meth:`_ensure_snapshot_dir`).

        Raises:
            SnapshotError: it could not be created.
        """
        return self._ensure_snapshot_dir(path, 0o700)

    def _ensure_disk_snapshot_dir(self, path: str, cluster_name: str,
                                  made_for_memory: set[tuple[int, int]]
                                  = frozenset()) -> None:
        """
        Create *path* when it is missing — ``0711``: QEMU, running as another
        user under ``qemu:///system``, opens the overlays there, so it must
        be able to search the directory, not list it — and see to a storage
        pool on it, named after *cluster_name*.

        A ``memory_snapshot_dir`` -- one this take made ``0700`` for the
        memory images (*made_for_memory*), or any that exists -- that is
        *path*, or on the way to it, is given search permission too: one
        directory for both, or one inside the other, would otherwise stop
        QEMU there. One this take did not make is named in a warning; the
        memory images in it keep their own modes.

        Under ``use_sudo: false`` the in-use scan reads a file the user
        cannot through its pool (#221). Without one the overlays there go
        unread, the scan fails, and every teardown keeps what it would have
        removed: the take still goes on, and a warning says so.

        Raises:
            SnapshotError: it could not be created or made searchable.
        """
        self._ensure_snapshot_dir(path, 0o711)
        memory_dirs = set(made_for_memory)
        for memory_snapshot_dir in self._cluster_memory_snapshot_dirs():
            try:
                st = os.stat(memory_snapshot_dir)
            except OSError:
                continue      # not there: nothing for QEMU to pass
            memory_dirs.add((st.st_dev, st.st_ino))
        try:
            changed = _search_through(path, memory_dirs)
        except OSError as exc:
            raise SnapshotError(
                f"could not make the snapshot directory {path} "
                f"searchable ({exc})") from exc
        for directory, identity, before, after in changed:
            if identity not in made_for_memory:
                self.logger.warning(
                    f"made {directory} searchable ({before:04o} -> "
                    f"{after:04o}): it is a memory_snapshot_dir, and QEMU "
                    f"must pass through it to the overlays in the "
                    f"disk_snapshot_dir {path}; the memory images there "
                    f"keep their own modes")
        prj_name = f'bprj__{self.config["project"]}__bprj'
        pool = self.session_for_cluster(cluster_name).ensure_pool_on(
            path, f"{prj_name}_{cluster_name}_disk_snapshots")
        if pool is None:
            self.logger.warning(
                f"no storage pool on the disk_snapshot_dir {path}: under "
                f"use_sudo: false the in-use scan cannot read the overlays "
                f"there, and every teardown keeps what it would remove until "
                f"one is defined on it")

    def _ensure_snapshot_dir(self, path: str,
                             mode: int) -> set[tuple[int, int]]:
        """
        Create *path*, and the directories on the way to it, when it is
        missing — the directory itself with *mode*, whatever the umask, and
        each one made on the way searchable by whoever *mode* lets search
        it. An existing directory is left as it is.

        Never a cluster workdir that does not exist, under any name: that is
        not this command's to create, so a *path* inside one, or equal to
        it, is refused (:func:`_dirs_made_for`).

        Returns:
            The identities — ``(st_dev, st_ino)`` — of the directories it
            made; none when *path* exists.

        Raises:
            SnapshotError: it could not be created, or creating it would also
                create a missing cluster workdir — or whether it would
                cannot be told; or it exists and is not a directory.
        """
        try:
            anchor, made = _dirs_made_for(path)
        except OSError as exc:
            raise SnapshotError(
                f"could not create the snapshot directory {path} "
                f"({exc})") from exc
        if not made:
            if not os.path.isdir(path):
                raise SnapshotError(
                    f"the snapshot directory {path} is not a directory")
            return set()
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            workdir = cluster.get('workdir') if isinstance(cluster, dict) else None
            if not workdir:
                continue
            try:
                workdir_anchor, makes_workdir = _dirs_made_for(
                    os.path.expanduser(workdir))
            except OSError as exc:
                raise SnapshotError(
                    f"could not create the snapshot directory {path}: whether "
                    f"that would also create {workdir}, the workdir of "
                    f"cluster {cluster_name}, cannot be told ({exc})") from exc
            if (makes_workdir and workdir_anchor == anchor
                    and made[:len(makes_workdir)] == makes_workdir):
                raise SnapshotError(
                    f"could not create the snapshot directory {path}: that "
                    f"would also create {workdir}, the workdir of cluster "
                    f"{cluster_name}, which does not exist — provision that "
                    f"cluster first, or set the snapshot directory outside it")
        identities: set[tuple[int, int]] = set()
        try:
            os.makedirs(path, mode=mode, exist_ok=True)
            # makedirs gives *mode* to the last one only, through the umask
            head = path.rstrip(os.sep)
            for depth in range(len(made)):
                st = os.stat(head)
                if depth:
                    os.chmod(head, stat.S_IMODE(st.st_mode) | (mode & 0o111))
                else:
                    os.chmod(head, mode)
                identities.add((st.st_dev, st.st_ino))
                head = os.path.dirname(head)
        except OSError as exc:
            raise SnapshotError(
                f"could not create the snapshot directory {path} "
                f"({exc})") from exc
        return identities

    ### start snapshot functions ####
    def snapshot_list(self, cli_args):
        """
        List snapshots of the VMs and docker-compose clusters in the project.
        """
        # Ensure provider configs reflect runtime settings
        self._update_sessions_with_runtime()

        unread = []
        for full_vm_name, cluster_name, vm_name, _workdir in (
                self._select_vm_targets(cli_args)):
            # the VM as conf.yml names it, as a docker-compose cluster's
            # block below opens; the domain's name is in the session's -v line
            self.logger.status(f"vm: {vm_name} (cluster {cluster_name})")
            listed = self.session_for_cluster(cluster_name).snapshot_list(
                full_vm_name)
            if listed is None:
                unread.append(full_vm_name)
        # docker-compose clusters (docker commit-backed, D3)
        for cname, cluster in self._select_dc_clusters(cli_args):
            self.logger.status(f"cluster: {cname} (docker-compose)")
            snaps = self.session_for_cluster(cname).snapshot_list_cluster(cname, cluster)
            if snaps is None:
                # its record could not be read: not a cluster with none
                unread.append(cname)
                continue
            if not snaps:
                self.logger.status("  (no snapshots)")
            for name in sorted(snaps, key=lambda k: snaps[k].get('created', '')):
                snap = snaps[name]
                self.logger.status(
                    f"  {name}  created={snap.get('created', '?')}  "
                    f"{snap.get('description', '')}".rstrip())
                for box, tag in (snap.get('boxes') or {}).items():
                    self.logger.status(f"      {box}: {tag}")
        if unread:
            raise SnapshotError(
                f"could not list the snapshots of {', '.join(unread)} "
                f"(see the errors above)")

    def snapshot_log(self, cli_args):
        """
        Aggregated git-log-style view of snapshots across every VM.

        Each unique snapshot name becomes one row showing description,
        creation time, the list of VMs that have it, and a ``← current``
        marker if it's the current snapshot for any VM. Default ordering
        is newest-first by chain depth (with creation_time as tiebreaker);
        ``--reverse`` flips it. ``--no-graph`` suppresses the leftmost
        ``*``/``|`` column; ``--json`` emits machine-readable output
        matching the shape of ``boxman ps --json``.

        A VM whose snapshot list cannot be read has no row, and the rest
        are printed all the same; then the command fails, in one line
        naming each such VM and what virsh said. Under ``--json`` that line
        is on stderr and the document, of what could be read, on stdout.

        Raises:
            SnapshotError: a VM's snapshot list could not be read.
        """
        # 1. Per-VM data.
        per_vm: dict[str, dict] = {}
        unread: list[str] = []
        for full_vm_name, cluster_name, _vm_name, _workdir in (
                self._select_vm_targets(cli_args)):
            session = self.session_for_cluster(cluster_name)
            try:
                per_vm[full_vm_name] = session.snapshot_log_data(full_vm_name)
            except SnapshotError as exc:
                # in the error the command ends with: the logger is silent
                # for this verb (app.py), so a logged one reaches no one
                unread.append(str(exc))
        self._print_snapshot_log(per_vm, cli_args, read_all=not unread)
        if unread:
            raise _lists_not_read(unread)

    def _print_snapshot_log(self, per_vm: dict[str, dict], cli_args,
                            read_all: bool) -> None:
        """
        Print :meth:`snapshot_log`'s rows, of the VMs in *per_vm*. With no
        row, the JSON is ``[]``, and the text ``(no snapshots)`` only when
        *read_all* -- every selected VM's list was read: it is never said
        of a list that could not be read.
        """
        from boxman.utils.snapshot_graph import render_graph

        prj_name = f'bprj__{self.config["project"]}__bprj'
        prj_prefix = f'{prj_name}_'

        if not any(d.get('chain') for d in per_vm.values()):
            if getattr(cli_args, 'as_json', False):
                # the list of rows below, with no row in it: still JSON
                print(json.dumps([], indent=2))
            elif read_all:
                # printed, as the rows are: the logger is silent for this
                # verb (app.py), so a logged line never reached anyone. The
                # words of snapshot list's, in place of the rows
                print("(no snapshots)")
            return

        # 2. Aggregate by snapshot name.
        aggregated: dict[str, dict] = {}
        for full_vm_name, data in per_vm.items():
            short_vm = full_vm_name[len(prj_prefix):] \
                if full_vm_name.startswith(prj_prefix) else full_vm_name
            current = data.get('current')
            for snap in data.get('chain', []):
                name = snap['name']
                entry = aggregated.setdefault(name, {
                    'name': name,
                    'description': snap.get('description', ''),
                    'creation_time': snap.get('creation_time'),
                    'parent': snap.get('parent'),
                    'depth': snap.get('depth', 0),
                    'vms': [],
                    'current_for': [],
                    'disk_only_for': [],
                })
                entry['vms'].append(short_vm)
                # a VM shut off when the snapshot was taken has no memory
                # in it: restoring it leaves that VM shut off
                if snap.get('disk_only'):
                    entry['disk_only_for'].append(short_vm)
                # Take the max depth seen across VMs (handles partial-take
                # divergence where some VMs have a deeper chain).
                entry['depth'] = max(entry['depth'], snap.get('depth', 0))
                ct = snap.get('creation_time')
                if ct and (not entry.get('creation_time')
                           or ct > entry['creation_time']):
                    entry['creation_time'] = ct
                # Description and parent: first-write-wins; usually
                # consistent across VMs for a given snapshot name.
                if not entry.get('description'):
                    entry['description'] = snap.get('description', '')
                if not entry.get('parent'):
                    entry['parent'] = snap.get('parent')
                if current == name:
                    entry['current_for'].append(short_vm)

        # 3. Sort: newest-first by depth desc, then creation_time desc.
        rows = sorted(
            aggregated.values(),
            key=lambda r: (r['depth'], r.get('creation_time') or ''),
            reverse=True,
        )

        max_count = getattr(cli_args, 'max_count', None)
        if max_count is not None and max_count >= 0:
            rows = rows[:max_count]

        if getattr(cli_args, 'reverse', False):
            rows = list(reversed(rows))

        # 4. Render.
        if getattr(cli_args, 'as_json', False):
            payload = [
                {
                    'name': r['name'],
                    'description': r['description'],
                    'creation_time': r.get('creation_time'),
                    'parent': r.get('parent'),
                    'depth': r['depth'],
                    'vms': sorted(r['vms']),
                    'current_for': sorted(r['current_for']),
                    'disk_only_for': sorted(r['disk_only_for']),
                }
                for r in rows
            ]
            print(json.dumps(payload, indent=2))
            return

        if getattr(cli_args, 'no_graph', False):
            entries: list[tuple[str, dict | None]] = [('', r) for r in rows]
        else:
            entries = render_graph(rows)

        # Column widths (only over real rows — transitions skip the columns).
        real = [r for _, r in entries if r is not None]
        name_w = max((len(r['name']) for r in real), default=4)
        time_w = max((len(r.get('creation_time') or '') for r in real),
                     default=10)

        for prefix, row in entries:
            if row is None:
                print(prefix)
                continue
            current_for = row['current_for']
            vms_total = len(row['vms'])
            cur_marker = ''
            if current_for:
                if len(current_for) == vms_total:
                    cur_marker = '  ← current'
                else:
                    cur_marker = f"  ← current ({len(current_for)}/{vms_total})"
            disk_only_for = row['disk_only_for']
            disk_marker = ''
            if disk_only_for:
                if len(disk_only_for) == vms_total:
                    disk_marker = '  (disk only)'
                else:
                    disk_marker = (f"  (disk only: "
                                   f"{','.join(sorted(disk_only_for))})")
            vm_list = ','.join(sorted(row['vms']))
            description = row.get('description') or ''
            ctime = row.get('creation_time') or '?'
            print(
                f"{prefix}{row['name']:<{name_w}}  "
                f"{ctime:<{time_w}}  "
                f"\"{description}\"  "
                f"[{vm_list}]{disk_marker}{cur_marker}"
            )

    def _select_vm_targets(self, cli_args, *, with_left_out: bool = False,
                           refuse_unknown: bool = True):
        """
        Resolve the VMs selected by the ``--cluster`` / ``--vms`` flags.

        Returns a list of ``(full_vm_name, cluster_name, vm_name, workdir)``
        tuples, filtered by:

        * ``--cluster <name>`` — restrict to a single cluster (raises
          :class:`ConfigError` if the cluster is unknown);
        * ``--vms <csv>`` — restrict to specific VMs, each matched against
          either the bare VM name (``node01``) or the cluster-qualified short
          name (``cluster_1_node01``). The default ``'all'`` selects every VM.
          A name no VM of the project has, in any cluster, selects nothing
          and is refused (:class:`ConfigError`), unless *refuse_unknown* is
          false: for a caller that refuses it in its own words.

        Both filters compose: ``--cluster cluster_2 --vms node01`` selects
        only ``cluster_2``'s ``node01``. With neither flag the result is every
        VM in every cluster — preserving the previous whole-project behaviour.

        The VMs of a cluster this command leaves out (:meth:`leave_out`: its
        provider cannot do what the sub-command needs, and the CLI said so)
        are not selected, unless *with_left_out*: for a caller that asks
        which VMs the flags name, not which to act on.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'

        cluster_filter = getattr(cli_args, 'cluster', None)
        vms_raw = getattr(cli_args, 'vms', None)
        if vms_raw is None:
            vms_raw = 'all'

        vm_filter: set | None = None
        if isinstance(vms_raw, (list, tuple)):
            vm_filter = {str(v).strip() for v in vms_raw if str(v).strip()}
        elif str(vms_raw).strip().lower() != 'all':
            vm_filter = {v.strip() for v in str(vms_raw).split(',') if v.strip()}
        if vm_filter is not None and not vm_filter:
            vm_filter = None

        clusters = self.config['clusters']
        if cluster_filter is not None and cluster_filter not in clusters:
            raise ConfigError(
                f"cluster '{cluster_filter}' not found in config "
                f"(available: {', '.join(clusters) or '(none)'})"
            )
        if vm_filter is not None and refuse_unknown:
            # the VMs of every cluster whose units are VMs, as its provider's
            # spec says (scope 'vm'); one whose provider no spec names, as
            # before, is taken for one
            specs = {name: provider_spec(self.provider_type_for_cluster(name))
                     for name in clusters}
            known = {name
                     for cluster_name, cluster in clusters.items()
                     if specs[cluster_name] is None
                     or specs[cluster_name].scope == 'vm'
                     for vm_name in (cluster.get('vms') or {})
                     for name in (vm_name, f"{cluster_name}_{vm_name}")}
            unknown = sorted(vm_filter - known)
            if unknown:
                raise ConfigError(
                    f"--vms: this project has no VM named "
                    f"{', '.join(repr(name) for name in unknown)}")

        targets = []
        for cluster_name, cluster in clusters.items():
            if cluster_filter is not None and cluster_name != cluster_filter:
                continue
            if self._is_compose_cluster(cluster_name):
                # docker-compose clusters carry ``boxes:``, not ``vms:`` —
                # they are selected via ``_select_dc_clusters`` instead.
                continue
            if cluster_name in self._clusters_left_out and not with_left_out:
                continue
            workdir = os.path.expanduser(cluster['workdir'])
            for vm_name in cluster.get('vms', {}):
                short_name = f"{cluster_name}_{vm_name}"
                if vm_filter is not None and not (
                    vm_name in vm_filter or short_name in vm_filter
                ):
                    continue
                full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
                targets.append((full_vm_name, cluster_name, vm_name, workdir))
        return targets

    def vm_selection_checks(self, cli_args) -> None:
        """
        What a verb that acts on the project's VMs, or on those
        ``--cluster`` / ``--vms`` select, refuses from the config and its
        arguments alone: a cluster with no workdir
        (:meth:`validate_cluster_workdirs`; selecting its VMs ended in a
        ``KeyError`` traceback), and a cluster or a VM the project does not
        have (:meth:`_select_vm_targets`). The CLI makes the check before it
        starts the runtime (``Verb.precheck``); the verb selects again, with
        the same answer.
        """
        self.validate_cluster_workdirs()
        self._select_vm_targets(cli_args)

    def teardown_checks(self, cli_args) -> None:
        """
        ``deprovision``'s and ``destroy``'s refusals of the config alone,
        made by the CLI before it starts the runtime, so before anything is
        torn down: a cluster with no workdir (:meth:`vm_selection_checks`),
        and a ``memory_snapshot_dir`` or ``disk_snapshot_dir`` that names no
        directory. The teardown looks for the VMs' files in all of them, and
        met one it could not use with some of the VMs or networks gone.

        A directory only the runtime cannot see is not refused, as
        ``snapshot take`` does: there is nothing of the VMs' in it to find.

        Raises:
            ConfigError: naming the cluster and the key.
        """
        self.vm_selection_checks(cli_args)
        self._cluster_memory_snapshot_dirs()
        self._cluster_disk_snapshot_dirs()

    def snapshot_take_checks(self, cli_args) -> None:
        """
        ``snapshot take``'s refusals of the config and its arguments alone,
        made by the CLI before it starts the runtime: a snapshot directory
        it cannot use (:meth:`validate_snapshot_dirs`), and the VMs it
        selects (:meth:`vm_selection_checks`). The take makes them again,
        first.
        """
        self.validate_snapshot_dirs()
        self.vm_selection_checks(cli_args)

    def snapshot_delete_checks(self, cli_args) -> None:
        """
        ``snapshot delete``'s refusals of its arguments alone, made by the
        CLI before it starts the runtime, and by the delete before it
        deletes anything: no ``--name``, and the VMs it selects
        (:meth:`vm_selection_checks`).

        Raises:
            SnapshotError: no snapshot is named.
            ConfigError: a cluster or VM the project does not have.
        """
        if not cli_args.snapshot_name:
            raise SnapshotError("snapshot name is required for delete")
        self.vm_selection_checks(cli_args)

    def snapshot_take(self, cli_args):
        """
        Take a snapshot of the selected VMs (parallel), then verify each one.
        docker-compose clusters are snapshotted per-cluster via ``docker
        commit`` (decision D3; named volumes are NOT captured).

        Honours ``--cluster`` / ``--vms`` so a single cluster (or VM) can be
        snapshotted independently in a multi-cluster project.
        """
        # Ensure provider configs reflect runtime settings
        self._update_sessions_with_runtime()

        # Every check, and every directory made, before anything is
        # snapshotted: the docker-compose clusters are, first.
        self.validate_snapshot_dirs()
        # each VM's memory image goes to its cluster's memory_snapshot_dir,
        # its disk overlays to its disk_snapshot_dir (None: beside the disks)
        vm_targets = [
            (full_vm_name, cluster_name,
             self.cluster_memory_snapshot_dir(cluster_name),
             self.cluster_disk_snapshot_dir(cluster_name))
            for full_vm_name, cluster_name, _vm_name, _workdir
            in self._select_vm_targets(cli_args)
        ]
        self._refuse_taking_managed_saves(
            [full_vm_name for full_vm_name, *_rest in vm_targets],
            cli_args.snapshot_name)
        # a memory_snapshot_dir is made on first use; a workdir exists by now
        made_for_memory: set[tuple[int, int]] = set()
        for memory_snapshot_dir in self._cluster_memory_snapshot_dirs():
            if any(d == memory_snapshot_dir for _vm, _c, d, _o in vm_targets):
                made_for_memory |= self._ensure_memory_snapshot_dir(
                    memory_snapshot_dir)
        for disk_snapshot_dir in self._cluster_disk_snapshot_dirs():
            users = [c for _vm, c, _d, o in vm_targets if o == disk_snapshot_dir]
            if users:
                self._ensure_disk_snapshot_dir(disk_snapshot_dir, users[0],
                                               made_for_memory)

        # docker-compose clusters first (cluster-scoped, D3). Failures are
        # isolated per cluster so a dc cluster that isn't up can't stop the
        # VMs of a mixed project from being snapshotted.
        def _take_cluster(cname, cluster) -> bool:
            if not self.session_for_cluster(cname).snapshot_take_cluster(
                    cname, cluster, cli_args.snapshot_name,
                    getattr(cli_args, 'snapshot_descr', '') or ''):
                return False
            # one snapshot of the whole cluster: one line, as for a VM
            self.logger.status(
                f"snapshot ok: cluster {cname} / '{cli_args.snapshot_name}'")
            return True

        dc_done, dc_failed = self._for_each_dc_cluster(
            cli_args, 'take', _take_cluster)

        if not vm_targets:
            if not dc_done:
                self.logger.warning(
                    "no VMs or containers matched the given "
                    "--cluster/--vms selection")
            self._exit_if_dc_failed(dc_failed, 'take')
            return

        compress_memory = getattr(cli_args, 'compress_memory', False)
        compress_level = getattr(cli_args, 'memory_compress_level', 3)
        force = getattr(cli_args, 'force', False)

        def _take(full_vm_name, vm_dir, disk_dir, snapshot_name, description):
            # The provider returns False for a take it refused. Dropping
            # that made the worker succeed on a snapshot it never wrote —
            # and the verification below can pass an *older* snapshot of
            # the same name left on disk, so nothing downstream notices.
            created = self.session_for_vm(full_vm_name).snapshot_take(
                vm_name=full_vm_name,
                vm_dir=vm_dir,
                snapshot_name=snapshot_name,
                description=description,
                compress_memory=compress_memory,
                compress_level=compress_level,
                force=force,
                disk_dir=disk_dir)
            if not created:
                raise SnapshotError(
                    f"provider refused to create snapshot "
                    f"'{snapshot_name}' for {full_vm_name}")

        processes = [
            (full_vm_name, _take,
             (full_vm_name, vm_dir, disk_dir,
              cli_args.snapshot_name, cli_args.snapshot_descr))
            for full_vm_name, _cluster, vm_dir, disk_dir in vm_targets
        ]
        _results, take_failures = self._run_parallel(
            processes, op_label='snapshot take')

        # Verify every snapshot in the main process after all takes complete.
        self.logger.info("verifying snapshots after take...")
        invalid: list[str] = []
        for full_vm_name, *_dirs in vm_targets:
            valid, errors = self.session_for_vm(full_vm_name).validate_snapshot(
                full_vm_name, cli_args.snapshot_name)
            if valid:
                # what the take did: printed by default, hidden by -q. Not
                # for a VM whose take failed: an older snapshot of the name
                # is what is valid there
                if full_vm_name not in take_failures:
                    self.logger.status(
                        f"snapshot ok: {full_vm_name} / "
                        f"'{cli_args.snapshot_name}'")
            else:
                invalid.append(full_vm_name)
                for err in errors:
                    self.logger.error(
                        f"snapshot invalid: {full_vm_name} / '{cli_args.snapshot_name}': {err}")

        # A take that failed has to be reported even when verification
        # passed: validating an older snapshot of the same name would
        # otherwise turn a refused take into a clean exit 0.
        if take_failures or invalid:
            problems = []
            if take_failures:
                problems.append(
                    f"take failed for {', '.join(sorted(take_failures))}")
            if invalid:
                problems.append(
                    f"verification failed for {', '.join(sorted(invalid))}")
            raise SnapshotError(
                f"snapshot '{cli_args.snapshot_name}': "
                f"{'; '.join(problems)} — check the errors above")

        self.logger.info("all snapshots verified successfully")
        self._exit_if_dc_failed(dc_failed, 'take')

    def _refuse_taking_managed_saves(self, vm_names, snapshot_name) -> None:
        """
        Refuse a take while one of *vm_names* holds managed saved state.

        ``boxman down`` saves a VM that way. A snapshot of it can hold its
        disks but not that memory, and libvirt takes one all the same; the
        next start then restores the memory against the disks as they were
        before the snapshot, so the guest writes into the snapshot's
        backing files (measured on libvirt 10.10). The provider refuses
        such a VM too; asking here first refuses before anything is
        snapshotted, so one saved VM does not leave the others snapshotted
        without it.

        An unanswerable probe counts as saved, as in
        :meth:`_refuse_managed_save_conflicts`.

        Raises:
            SnapshotError: naming every such VM and both ways out.
        """
        saved = []
        for full_vm_name in vm_names:
            if not self._vm_can(full_vm_name, 'snapshots'):
                continue
            answer = self.session_for_vm(full_vm_name).has_managed_save(
                full_vm_name)
            if answer is None:
                saved.append(
                    f"{full_vm_name}: could not determine whether it holds "
                    f"managed saved state")
            elif answer:
                saved.append(f"{full_vm_name}: holds managed saved state")

        if not saved:
            return

        raise SnapshotError(
            f"refusing to take snapshot '{snapshot_name}': a VM that holds "
            f"managed saved state (`boxman down` saves it that way) would be "
            f"snapshotted without that memory, and its next start would "
            f"restore the memory against the disks as they were before the "
            f"snapshot.\n  - "
            + "\n  - ".join(saved)
            + "\n\nRun `boxman up` first, then take the snapshot. Or discard "
              "the saved memory with\n"
              "    virsh managedsave-remove <domain>\n"
              "and take a disk-only snapshot of the shut-off VM. Nothing was "
              "snapshotted.")

    def snapshot_restore(self, cli_args):
        """
        Restore the state of the selected VMs from a snapshot (parallel).

        Honours ``--cluster`` / ``--vms`` so a single cluster (or VM) can be
        rolled back independently in a multi-cluster project.

        Workflow
        --------
        1. Resolve snapshot names in the main process (use latest if not specified).
        2. Pre-validate ALL resolved snapshots; abort if any are invalid.
        3. Run parallel restores, tracking per-VM success via a Queue.
        4. Retry failed VMs in subsequent rounds until ALL succeed.

        Both provider types are resolved and validated **before either is
        mutated**: a docker-compose restore is a destructive
        ``up --force-recreate``, so running it ahead of the VM pre-validation
        would let an invalid VM snapshot abort the command with the containers
        already recreated — a partial restore, despite the pre-validation
        contract above.
        """
        # Ensure provider configs reflect runtime settings
        self._update_sessions_with_runtime()

        # ── 0. Resolve + validate docker-compose clusters (cluster-scoped,
        #      D3). Nothing is mutated here — the recreate happens in step 3
        #      once the VM snapshots have been validated too.
        dc_plan = []      # [(cluster_name, cluster_cfg, resolved_snapshot)]
        dc_selected = False
        dc_abort = False
        for cname, cluster in self._select_dc_clusters(cli_args):
            dc_selected = True
            session = self.session_for_cluster(cname)
            snap = session.snapshot_resolve_cluster(
                cname, cluster, cli_args.snapshot_name)
            if snap is None:
                self.logger.error(f"[{cname}] no snapshots to restore")
                continue
            if not cli_args.snapshot_name:
                self.logger.info(f"[{cname}] resolved latest snapshot: '{snap}'")
            valid, errors = session.validate_snapshot_cluster(cname, cluster, snap)
            if valid:
                self.logger.info(f"snapshot ok: [{cname}] / '{snap}'")
                dc_plan.append((cname, cluster, snap))
            else:
                dc_abort = True
                for err in errors:
                    self.logger.error(
                        f"snapshot invalid: [{cname}] / '{snap}': {err}")

        selected = self._select_vm_targets(cli_args)
        if not selected and not dc_plan:
            if not dc_selected:
                self.logger.warning(
                    "no VMs or containers matched the given "
                    "--cluster/--vms selection")
            if dc_abort:
                raise SnapshotError(
                    "aborting restore — one or more snapshots have errors "
                    "(see above)")
            return

        if not selected:
            # containers only: nothing to pre-validate on the libvirt side
            if dc_abort:
                raise SnapshotError(
                    "aborting restore — one or more snapshots have errors "
                    "(see above)")
            self._exit_if_dc_failed(self._restore_dc_plan(dc_plan), 'restore')
            return

        # ── 1. Resolve snapshot names ────────────────────────────────────────
        vm_targets = []  # list of (full_vm_name, resolved_snapshot_name)
        for full_vm_name, _cluster_name, _vm_name, _workdir in selected:
            snap_name = cli_args.snapshot_name
            if not snap_name:
                snap_name = self.session_for_vm(full_vm_name).get_latest_snapshot(full_vm_name)
                if snap_name is None:
                    raise SnapshotError(
                        f"no snapshot found for {full_vm_name}, aborting restore")
                self.logger.info(
                    f"resolved latest snapshot for {full_vm_name}: '{snap_name}'")
            vm_targets.append((full_vm_name, snap_name))

        # ── 2. Pre-validate all snapshots ────────────────────────────────────
        self.logger.info("pre-validating snapshots before restore...")
        abort = dc_abort   # a bad container snapshot aborts the whole restore
        for full_vm_name, snap_name in vm_targets:
            valid, errors = self.session_for_vm(full_vm_name).validate_snapshot(full_vm_name, snap_name)
            if valid:
                self.logger.info(f"snapshot ok: {full_vm_name} / '{snap_name}'")
            else:
                abort = True
                for err in errors:
                    self.logger.error(
                        f"snapshot invalid: {full_vm_name} / '{snap_name}': {err}")

        if abort:
            raise SnapshotError(
                "aborting restore — one or more snapshots have errors (see above)")

        self._refuse_managed_save_conflicts(vm_targets)

        # ── 3. Everything validated: mutate. Containers first (fast, coarse),
        #      then the parallel VM restores below. A dc failure is reported
        #      now but only exits after the VMs have had their turn.
        dc_failed = self._restore_dc_plan(dc_plan)

        # ── 3 & 4. Parallel restore with retry until all succeed ─────────────
        def _restore(full_vm_name, snapshot_name):
            """``(ok, fatal_reason)`` — a reason means do not retry.

            A revert that ran and then could not put the overlays back is
            not a candidate for another round: the retry would run
            ``snapshot-revert`` again, which is the destructive half. The
            worker turns it into a value so the loop can tell it from an
            ordinary failure without matching on message text.
            """
            try:
                return (bool(self.session_for_vm(full_vm_name).snapshot_restore(
                    full_vm_name, snapshot_name)), None)
            except SnapshotRecoveryError as exc:
                return (False, str(exc))

        pending = list(vm_targets)
        max_rounds = 20
        # kept across rounds so the give-up message below can say *why* each
        # VM is still failing. A restore that refuses because its overlay
        # backup could not be made (#164 CL-D1) is retried like any other
        # failure, and twenty rounds of retries would otherwise bury the one
        # line that explains it.
        last_failures: dict[str, str] = {}
        # VMs whose revert ran but whose overlays could not be put back.
        # These leave the retry loop immediately — see _restore above.
        unrecoverable: dict[str, str] = {}

        for round_num in range(1, max_rounds + 1):
            self.logger.info(
                f"restore round {round_num}: {len(pending)} VM(s) to restore")

            # _run_parallel reports raised/killed workers as failures too, so
            # a dying child can no longer look like a successful restore.
            results, failures = self._run_parallel(
                [(vm, _restore, (vm, snap)) for vm, snap in pending],
                op_label='snapshot restore')
            last_failures = failures

            failed = []
            for vm, snap in pending:
                ok, fatal = results.get(vm) or (False, None)
                if fatal:
                    self.logger.error(f"unrecoverable: {vm}: {fatal}")
                    unrecoverable[vm] = fatal
                elif vm not in failures and ok:
                    # once per VM, whichever round it was restored in
                    self.logger.status(f"restored: {vm} to '{snap}'")
                else:
                    self.logger.warning(f"failed: {vm} to '{snap}', will retry")
                    failed.append((vm, snap))

            pending = failed
            if not pending:
                break
            if round_num < max_rounds:
                self.logger.info(f"{len(failed)} VM(s) failed, retrying in 3s...")
                time.sleep(3)

        # every group goes in one message. Raising on the containers, or
        # on `pending`, before the rest would drop the terminal VMs -- the
        # ones carrying the manual recovery commands, and the most urgent
        # outstanding work -- from the last thing the operator reads.
        if pending or unrecoverable or dc_failed:
            parts = []
            if dc_failed:
                parts.append(
                    "failed for docker-compose cluster(s): "
                    + ", ".join(dc_failed))
            if pending:
                parts.append(
                    f"gave up after {max_rounds} rounds. still failing: "
                    + "; ".join(
                        # a worker that returned False rather than raising
                        # leaves no reason here — it logged its own above
                        f"{vm} ({last_failures.get(vm, 'see the errors above')})"
                        for vm, _ in pending))
            if unrecoverable:
                parts.append(
                    "reverted these VMs but could not put back the overlays "
                    "the revert deleted: "
                    + "; ".join(f"{vm} ({why})"
                                for vm, why in sorted(unrecoverable.items())))
            raise SnapshotError("restore " + " Also: ".join(parts))

        self.logger.info("all VMs restored successfully")

    def _refuse_managed_save_conflicts(self, vm_targets) -> None:
        """
        Refuse a revert that libvirt will not perform.

        libvirt will not revert a domain holding managed saved state to a
        snapshot that captured no memory. The restore loop below retries every
        failure up to twenty times, three seconds apart, so a refusal that can
        never succeed costs a minute of spinning and then reports only that
        the restore "gave up" (#164 FB-3).

        An unanswerable probe counts as a conflict. The alternative is to
        assume the revert is fine and let the loop discover otherwise.

        Raises:
            SnapshotError: naming every conflicting VM and both ways out.
        """
        conflicts = []
        for full_vm_name, snapshot_name in vm_targets:
            if not self._vm_can(full_vm_name, 'snapshots'):
                continue
            session = self.session_for_vm(full_vm_name)

            saved = session.has_managed_save(full_vm_name)
            if saved is None:
                conflicts.append(
                    f"{full_vm_name}: could not determine whether it holds "
                    f"managed saved state")
                continue
            if not saved:
                continue

            has_memory = session.snapshot_has_memory(
                full_vm_name, snapshot_name)
            if has_memory is True:
                continue
            if has_memory is None:
                conflicts.append(
                    f"{full_vm_name}: holds managed saved state, and whether "
                    f"snapshot '{snapshot_name}' captured memory could not be "
                    f"determined")
            else:
                conflicts.append(
                    f"{full_vm_name}: holds managed saved state, and snapshot "
                    f"'{snapshot_name}' captured no memory")

        if not conflicts:
            return

        raise SnapshotError(
            "refusing to restore: libvirt will not revert a domain that "
            "holds managed saved state to a snapshot without memory.\n  - "
            + "\n  - ".join(conflicts)
            + "\n\nEither discard the saved memory first:\n"
              "    virsh managedsave-remove <domain>\n"
              "or bring the guest up so the saved state is consumed, then "
              "restore. Nothing was changed.")

    def snapshot_delete(self, cli_args):
        """
        Delete a snapshot of the selected VMs.

        Honours ``--cluster`` / ``--vms`` so a snapshot can be removed from a
        single cluster (or VM) in a multi-cluster project.
        """
        # Ensure provider configs reflect runtime settings
        self._update_sessions_with_runtime()

        self.snapshot_delete_checks(cli_args)

        # docker-compose clusters (cluster-scoped, D3), failures isolated so
        # one cluster can't strand the others or the VMs.
        def _delete_cluster(cname, cluster) -> bool:
            if not self.session_for_cluster(cname).snapshot_delete_cluster(
                    cname, cluster, cli_args.snapshot_name):
                return False
            self.logger.status(
                f"Snapshot {cli_args.snapshot_name} deleted for cluster "
                f"{cname}")
            return True

        dc_done, dc_failed = self._for_each_dc_cluster(
            cli_args, 'delete', _delete_cluster)

        targets = self._select_vm_targets(cli_args)
        if not targets:
            if not dc_done:
                self.logger.warning(
                    "no VMs or containers matched the given "
                    "--cluster/--vms selection")
            self._exit_if_dc_failed(dc_failed, 'delete')
            return

        # The provider returns False for a delete it refused — an external
        # snapshot with newer ones above it, a broken chain. Reporting
        # "deleted" regardless told the user the snapshot was gone while it
        # was still on disk, and the command exited 0.
        refused: list[str] = []
        for full_vm_name, _cluster_name, _vm_name, _workdir in targets:
            deleted = self.session_for_cluster(_cluster_name).snapshot_delete(
                full_vm_name, cli_args.snapshot_name)
            if deleted:
                self.logger.status(
                    f"Snapshot {cli_args.snapshot_name} deleted for VM {full_vm_name}")
            else:
                refused.append(full_vm_name)

        if refused:
            # Report the docker-compose side first: it has already been
            # attempted and its failures are as relevant as these.
            if dc_failed:
                self.logger.error(
                    f"snapshot delete also failed for docker-compose "
                    f"cluster(s): {', '.join(dc_failed)}")
            raise SnapshotError(
                f"snapshot '{cli_args.snapshot_name}' could not be deleted "
                f"from {len(refused)} VM(s): {', '.join(sorted(refused))}. "
                f"See the preceding provider errors — an external snapshot "
                f"with newer snapshots above it has to be dropped with "
                f"`boxman snapshot collapse`.")

        self._exit_if_dc_failed(dc_failed, 'delete')

    @staticmethod
    def _collapse_one_vm(provider_config, full_vm_name, workdir, vm_info,
                         target, no_shutdown, dry_run):
        """Worker target for parallel snapshot collapse — must be picklable.

        Raises:
            SnapshotError: if the dry run rejected the target, if a
                shutdown boxman attempted was lost, or if the collapse or
                the restart failed. A running VM under ``--no-shutdown``
                stays a deliberate skip and is *not* a failure — the user
                asked for it. A shutdown boxman tried and lost is one:
                the snapshots it was asked to collapse are still there.

        Once boxman has powered a VM down the restart is attempted
        whatever the collapse did, so a failed collapse can never leave a
        guest that was running switched off. Both diagnostics survive
        when the collapse and the restart fail together.
        """
        from boxman.providers.libvirt.session import LibVirtSession
        from boxman.providers.libvirt.snapshot import SnapshotManager
        from boxman.providers.libvirt.storage import StorageManager

        snapshot_mgr = SnapshotManager(provider_config)
        storage = StorageManager(provider_config)
        # what every domain's snapshots record, asked once the collapse has
        # dropped its snapshots: a memory image another one records stays
        session = LibVirtSession({'provider': {'libvirt': provider_config}})

        if dry_run:
            # collapse_to() returns False for a target that does not
            # resolve. Discarding it let `--dry-run` exit 0 on a
            # misspelled snapshot name — the one thing it is asked to check.
            if not snapshot_mgr.collapse_to(full_vm_name, target, dry_run=True):
                raise SnapshotError(
                    f"collapse dry-run failed for {full_vm_name}: "
                    f"'{target}' is not a usable collapse target")
            return

        # told before the shutdown: a collapse it refuses -- a target that
        # is not there, snapshots on another branch it would drop unmerged
        # (#291) -- or one with nothing to drop leaves a running guest alone
        drops = snapshot_mgr.collapse_drops(full_vm_name, target)
        if drops is None:
            raise SnapshotError(
                f"collapse refused for {full_vm_name}: see the error above; "
                f"its snapshots were left untouched")
        if not drops:
            log.status(f"collapse: nothing is built on '{target}' on "
                       f"{full_vm_name}; nothing to collapse")
            return

        was_running = storage.is_running(full_vm_name)
        if was_running:
            if no_shutdown:
                # A requested skip, not a failure — the command exits 0,
                # so it must not log at error level.
                log.warning(
                    f"collapse: vm {full_vm_name} is running and "
                    f"--no-shutdown was passed; skipping")
                return
            if not storage.shutdown_and_wait(full_vm_name):
                raise SnapshotError(
                    f"collapse: shutdown failed for {full_vm_name}, its "
                    f"snapshots were left untouched")

        collapse_error = None
        restart_error = None
        try:
            if snapshot_mgr.collapse_to(
                    full_vm_name, target, dry_run=False,
                    recorded_in_use=session.memory_images_recorded):
                log.status(
                    f"collapse ok: {full_vm_name} — runs on '{target}' now; "
                    f"every other snapshot kept")
            else:
                collapse_error = f"collapse failed: {full_vm_name}"
        finally:
            if was_running:
                try:
                    if not storage.start(full_vm_name):
                        restart_error = (
                            f"collapse: failed to restart {full_vm_name}")
                except Exception as exc:
                    # Never let a restart blow-up mask the collapse failure.
                    restart_error = (
                        f"collapse: failed to restart {full_vm_name}: "
                        f"{type(exc).__name__}: {exc}")
                if restart_error:
                    log.error(restart_error)

        if collapse_error or restart_error:
            raise SnapshotError(
                '; '.join(m for m in (collapse_error, restart_error) if m))

    def snapshot_collapse(self, cli_args):
        """
        Collapse snapshots newer than ``--to`` into the live head per VM.

        Auto-shuts down running VMs by default (qemu-img rebase is
        offline-only). Use ``--no-shutdown`` to skip running VMs instead.
        Snapshots older than the target remain revertable; everything
        between target and head is merged into head and dropped. Refused,
        before any shutdown, while another branch is built on the target
        (``SnapshotManager.collapse_drops``).
        """
        target = cli_args.target
        dry_run = getattr(cli_args, 'dry_run', False)
        no_shutdown = getattr(cli_args, 'no_shutdown', False)
        yes = getattr(cli_args, 'yes', False)

        targets = []
        for full_vm_name, cluster_name, vm_name, workdir in (
                self._select_vm_targets(cli_args)):
            vm_info = self.config['clusters'][cluster_name]['vms'][vm_name] or {}
            targets.append((cluster_name, full_vm_name, workdir, vm_info))

        if not yes and not dry_run:
            self.logger.warning(
                f"about to collapse all snapshots newer than '{target}' "
                f"on {len(targets)} vm(s). This is irreversible — run "
                f"with --dry-run first if unsure, or pass --yes to skip "
                f"this prompt.")
            # printed, as every prompt's answer is: -q does not hide it
            try:
                confirm = input("continue? [y/N]: ").strip().lower()
            except EOFError:
                print("No input available, aborted.")
                return
            if confirm != 'y':
                print("Aborted.")
                return

        # each VM's chain is collapsed through its own cluster's provider
        # config (libvirt-specific managers built from it in the worker)
        processes = [
            (full_vm_name, SnapshotsMixin._collapse_one_vm,
             (self.session_for_cluster(cluster_name).provider_config,
              full_vm_name, workdir, vm_info, target, no_shutdown, dry_run))
            for cluster_name, full_vm_name, workdir, vm_info in targets
        ]
        _results, failures = self._run_parallel(
            processes, op_label='snapshot collapse')
        if failures:
            names = ', '.join(sorted(failures))
            raise SnapshotError(
                f"snapshot collapse failed for {len(failures)} VM(s) "
                f"({names}); see the preceding per-VM errors for the cause.")

    ### end snapshot functions ####
    ### start storage functions ####
    @staticmethod
    def _format_bytes(num: int | None) -> str:
        if num is None:
            return "-"
        for unit in ("B", "K", "M", "G", "T"):
            if abs(num) < 1024.0:
                return f"{num:.1f}{unit}"
            num /= 1024.0
        return f"{num:.1f}P"

    def storage_df(self, cli_args):
        """
        Per-VM disk usage table: virtual size, allocated, chain depth,
        snapshots, snapshot memory (.raw) total, estimated reclaim.

        A VM whose snapshot list cannot be read shows ``?`` for ``SNAPS``;
        once the table is printed the command fails, in one line naming
        each such VM and what virsh said.

        Raises:
            SnapshotError: a snapshot count the table shows could not be
                read.
        """
        from boxman.providers.libvirt.storage import vm_disk_paths

        rows = []
        unread: list[str] = []
        snap_mem_total_per_vm: dict[str, int] = {}
        for full_vm_name, cluster_name, vm_name, workdir in (
                self._select_vm_targets(cli_args)):
            # the VM's own cluster's session, never the default one
            session = self.session_for_cluster(cluster_name)
            storage = session.storage
            vm_info = self.config['clusters'][cluster_name]['vms'][vm_name] or {}
            disks = vm_disk_paths(workdir, full_vm_name, vm_info)
            why = None
            try:
                snap_count = storage.count_snapshots(full_vm_name)
            except SnapshotError as exc:
                snap_count, why = None, str(exc)
            # its workdir's memory images by name, as ever, and every one
            # its snapshots recorded, wherever it is — taken before a
            # memory_snapshot_dir was set or changed, it stays where it was
            # written. A memory_snapshot_dir is not read by name: another
            # VM's full name can begin with this one's. Each file once, by
            # identity: two names can lead to one (a symlink, a bind mount,
            # a hard link).
            images = list(storage.snapshot_memory_files(workdir,
                                                        full_vm_name))
            recorded = session.snapshot_memory_images(full_vm_name)
            if recorded is None:
                self.logger.warning(
                    f"{full_vm_name}: could not read its snapshots, so its "
                    f"SNAPMEM counts only the memory images in its workdir")
            else:
                images += [path for image in recorded.values()
                           for path in (image, f"{image}.zst")]
            mem_sizes: dict[tuple[int, int], int] = {}
            for path in images:
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    mem_sizes[(st.st_dev, st.st_ino)] = st.st_size
            mem_total = sum(mem_sizes.values())
            snap_mem_total_per_vm[full_vm_name] = mem_total
            rows_before = len(rows)
            for disk_path in disks:
                if not os.path.isfile(disk_path):
                    continue
                info = storage.disk_info(disk_path)
                chain = storage.disk_chain(disk_path)
                measure = storage.disk_measure(disk_path)
                disk_size = info.get('actual-size')
                virtual = info.get('virtual-size')
                required = measure.get('required')
                reclaim_est = (disk_size - required
                               if disk_size is not None and required is not None
                               else None)
                rows.append({
                    'vm': full_vm_name,
                    'disk': os.path.basename(disk_path),
                    'virtual': virtual,
                    'allocated': disk_size,
                    'chain': len(chain),
                    'snapshots': snap_count,
                    'snap_mem': mem_total,
                    'reclaim_est': reclaim_est,
                })
            # an error where the table shows the count: a VM with no disk
            # on the host, not made yet, has no row to show it in
            if why and len(rows) > rows_before:
                unread.append(why)

        # render
        header = (f"{'VM':<48}{'DISK':<28}{'VIRTUAL':>10}{'ALLOC':>10}"
                  f"{'CHAIN':>6}{'SNAPS':>7}{'SNAPMEM':>10}{'RECLAIM~':>10}")
        self.logger.status(header)
        self.logger.status("-" * len(header))
        for row in rows:
            line = (
                f"{row['vm']:<48}"
                f"{row['disk']:<28}"
                f"{self._format_bytes(row['virtual']):>10}"
                f"{self._format_bytes(row['allocated']):>10}"
                f"{row['chain']:>6}"
                f"{'?' if row['snapshots'] is None else row['snapshots']:>7}"
                f"{self._format_bytes(row['snap_mem']):>10}"
                f"{self._format_bytes(row['reclaim_est']):>10}"
            )
            self.logger.status(line)
        if not rows:
            self.logger.status("(no qcow2 disks found on host)")
        if unread:
            raise _lists_not_read(unread)

    def storage_trim(self, cli_args):
        """
        Run ``virsh domfstrim`` (qemu-guest-agent) on every running VM.
        Warns when a VM's disks lack ``discard='unmap'`` — fstrim will succeed
        but nothing will be returned to the host.
        """
        trim_failed: list[str] = []
        for full_vm_name, cluster_name, _v, _workdir in (
                self._select_vm_targets(cli_args)):
            # the VM's own cluster's session, never the default one
            storage = self.session_for_cluster(cluster_name).storage
            if not storage.is_running(full_vm_name):
                self.logger.warning(
                    f"skip trim: vm {full_vm_name} is not running")
                continue
            if not storage.has_discard_unmap(full_vm_name):
                self.logger.warning(
                    f"vm {full_vm_name}: no discard='unmap' on disks — fstrim "
                    f"will not reclaim host space. fix: edit the domain XML "
                    f"(`virsh edit {full_vm_name}`) or recreate via "
                    f"`boxman destroy && boxman up`.")
            if getattr(cli_args, 'dry_run', False):
                self.logger.status(f"[dry-run] would fstrim: {full_vm_name}")
                continue
            if not storage.fstrim_guest(full_vm_name):
                trim_failed.append(full_vm_name)
                self.logger.error(f"fstrim failed: {full_vm_name}")

        if trim_failed:
            raise SnapshotError(
                f"fstrim failed for {len(trim_failed)} VM(s): "
                f"{', '.join(trim_failed)} — see the preceding errors "
                f"for the cause.")

    @staticmethod
    def _compact_one_vm(provider_config, full_vm_name, workdir, vm_info,
                        method, drop_snapshots, no_shutdown, dry_run):
        """Worker target for parallel compact — must be picklable.

        Raises:
            SnapshotError: if its snapshot list could not be read, if a
                shutdown boxman attempted was lost, if any disk failed to
                compact, or if the restart failed. A running VM under
                ``--no-shutdown`` stays a deliberate skip and is *not* a
                failure; a shutdown boxman tried and lost is one, since the
                disks it was asked to compact are untouched.

        The snapshots are counted before anything is run on the VM, and a
        list virsh could not give is not one with none in it: the VM is
        refused, with virsh's reason, neither shut down nor compacted.
        ``auto`` flattens the chain (``convert``) of a VM it counts no
        snapshot for, and the refusal to flatten one that has them, without
        ``--drop-snapshots``, asks the same count.

        Once boxman has powered a VM down the restart is attempted
        whatever the disk loop did — including when it raised — so a
        failed compact can never leave a guest that was running switched
        off. Both diagnostics survive when a disk and the restart fail
        together.
        """
        from boxman.providers.libvirt.storage import StorageManager, vm_disk_paths

        storage = StorageManager(provider_config)
        disks = [p for p in vm_disk_paths(workdir, full_vm_name, vm_info)
                 if os.path.isfile(p)]
        if not disks:
            log.info(f"compact: no disks found for {full_vm_name}, skipping")
            return

        was_running = storage.is_running(full_vm_name)
        if was_running and no_shutdown:
            # A requested skip, not a failure (see _collapse_one_vm).
            log.warning(
                f"compact: vm {full_vm_name} is running and --no-shutdown "
                f"was passed; skipping")
            return
        try:
            has_snapshots = storage.count_snapshots(full_vm_name) > 0
        except SnapshotError as exc:
            raise SnapshotError(
                f"{' '.join(str(exc).split())}; whether a compact would drop "
                f"one cannot be told, so its disks were left untouched"
            ) from exc

        did_shutdown = False
        if was_running:
            if dry_run:
                log.status(f"[dry-run] would shutdown {full_vm_name}")
            else:
                if not storage.shutdown_and_wait(full_vm_name):
                    raise SnapshotError(
                        f"compact: shutdown failed for {full_vm_name}, its "
                        f"disks were left untouched")
                did_shutdown = True

        failed_disks: list[str] = []
        restart_error = None
        try:
            for disk_path in disks:
                before = storage.disk_info(disk_path).get('actual-size', 0)
                if dry_run:
                    measure = storage.disk_measure(disk_path)
                    est = measure.get('required')
                    log.status(
                        f"[dry-run] {full_vm_name}: would compact "
                        f"{os.path.basename(disk_path)} "
                        f"method={method} allocated={before} estimated_after={est}")
                    continue
                ok = storage.compact_disk(
                    disk_path,
                    method=method,
                    has_snapshots=has_snapshots,
                    drop_snapshots=drop_snapshots)
                after = storage.disk_info(disk_path).get('actual-size', 0)
                if ok:
                    log.info(
                        f"compact ok: {full_vm_name}/{os.path.basename(disk_path)} "
                        f"{before} -> {after}")
                else:
                    failed_disks.append(os.path.basename(disk_path))
                    log.error(
                        f"compact failed: {full_vm_name}/{os.path.basename(disk_path)}")
        finally:
            if did_shutdown:
                try:
                    if not storage.start(full_vm_name):
                        restart_error = (
                            f"compact: failed to restart {full_vm_name}")
                except Exception as exc:
                    # Never let a restart blow-up mask the compact failure.
                    restart_error = (
                        f"compact: failed to restart {full_vm_name}: "
                        f"{type(exc).__name__}: {exc}")
                if restart_error:
                    log.error(restart_error)

        problems = []
        if failed_disks:
            problems.append(
                f"compact failed for {full_vm_name}: {', '.join(failed_disks)}")
        if restart_error:
            problems.append(restart_error)
        if problems:
            raise SnapshotError('; '.join(problems))

    def storage_compact(self, cli_args):
        """
        Compact every VM's qcow2 file(s). Auto-shuts down running VMs by
        default (use ``--no-shutdown`` to skip running VMs instead). Refuses
        chain-flattening methods when snapshots exist unless
        ``--drop-snapshots`` is passed.

        A VM whose snapshot list virsh cannot give is refused, and nothing
        is run on it (:meth:`_compact_one_vm`); the others are compacted,
        and the command then fails naming it.
        """
        targets = []
        for full_vm_name, cluster_name, vm_name, workdir in (
                self._select_vm_targets(cli_args)):
            vm_info = self.config['clusters'][cluster_name]['vms'][vm_name] or {}
            targets.append((cluster_name, full_vm_name, workdir, vm_info))
        method = getattr(cli_args, 'method', 'auto')
        drop_snapshots = getattr(cli_args, 'drop_snapshots', False)
        no_shutdown = getattr(cli_args, 'no_shutdown', False)
        dry_run = getattr(cli_args, 'dry_run', False)

        # each VM through its own cluster's provider config, never the
        # default session's (docker-compose's, when it is named first)
        processes = [
            (full_vm_name, SnapshotsMixin._compact_one_vm,
             (self.session_for_cluster(cluster_name).provider_config,
              full_vm_name, workdir, vm_info,
              method, drop_snapshots, no_shutdown, dry_run))
            for cluster_name, full_vm_name, workdir, vm_info in targets
        ]
        _results, failures = self._run_parallel(
            processes, op_label='storage compact')
        if failures:
            names = ', '.join(sorted(failures))
            raise SnapshotError(
                f"storage compact failed for {len(failures)} VM(s) "
                f"({names}); see the preceding per-VM errors for the cause.")

    def storage_optimize(self, cli_args):
        """
        Trim every running VM (via guest agent) and compact every VM's
        qcow2 file(s). Auto-shutdown semantics from ``storage_compact`` apply.
        """
        if not getattr(cli_args, 'skip_trim', False):
            self.logger.info("storage optimize: phase 1 — trim (guest fstrim)")
            self.storage_trim(cli_args)
        else:
            self.logger.info("storage optimize: skipping trim phase (--skip-trim)")

        if not getattr(cli_args, 'skip_compact', False):
            self.logger.info("storage optimize: phase 2 — compact (host qcow2)")
            self.storage_compact(cli_args)
        else:
            self.logger.info("storage optimize: skipping compact phase (--skip-compact)")

    def storage_compress_snapshots(self, cli_args):
        """
        zstd-compress every snapshot's memory ``.raw`` file (or decompress
        with ``--decompress``). Use this retroactively on snapshots that
        were taken without ``--compress-memory``.

        Raises:
            SnapshotError: a VM's snapshots could not be read, or a file not
                converted, naming each; the others are converted first.
        """
        decompress = getattr(cli_args, 'decompress', False)
        level = getattr(cli_args, 'level', 3)
        action = "decompress" if decompress else "compress"
        failures: list[str] = []
        for full_vm_name, _c, _v, _workdir in self._select_vm_targets(cli_args):
            self.logger.info(f"storage {action}-snapshots: {full_vm_name}")
            processed, total, failed = self.session_for_vm(
                full_vm_name).compress_snapshots_memory(
                    full_vm_name, level=level, decompress=decompress)
            failures.extend(failed)
            # what the verb did: printed by default, hidden by -q. Not 0/0
            # of a VM whose files it could not find out
            if total or not failed:
                self.logger.status(
                    f"{action}ed {processed}/{total} snapshot memory file(s) "
                    f"for {full_vm_name}")
        if failures:
            raise _lists_not_read(failures)
