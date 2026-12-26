"""
The directories a ``snapshot take`` writes to (:class:`SnapshotDirs`): a
cluster's ``memory_snapshot_dir`` and ``disk_snapshot_dir``, made on first
use with the modes QEMU needs, never a missing cluster workdir with them,
and a storage pool on a ``disk_snapshot_dir``.
"""
import errno
import os
import stat

from boxman.exceptions import SnapshotError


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


class SnapshotDirs:
    """
    Making a snapshot directory, as the manager did. What the project's
    config says is handed in, each read where these methods read it: the
    config itself (*config*: its name, and every cluster's ``workdir``),
    the manager's reader of every cluster's ``memory_snapshot_dir``
    (*cluster_memory_snapshot_dirs*), and its session of a cluster
    (*session_for_cluster*).
    """

    def __init__(self, logger, config, cluster_memory_snapshot_dirs=None,
                 session_for_cluster=None):
        self.logger = logger
        self.config = config
        self._cluster_memory_snapshot_dirs = cluster_memory_snapshot_dirs
        self.session_for_cluster = session_for_cluster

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
