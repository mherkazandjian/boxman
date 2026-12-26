"""
Keep libvirt's storage pools in step with the files boxman removes itself.

``virt-install`` and ``virt-clone`` create a directory pool for every
directory they are handed, so a VM's workdir is usually a pool. Since
teardown no longer lets libvirt delete storage (#208), a file boxman
removes stays listed in its pool until the pool is refreshed. A stale
entry does not stop a later ``virt-clone`` to the same path (checked on
libvirt 10.0), but the pool then lists files that are gone — to
``vol-list``, virt-manager and any volume lookup by path — so the pools
are refreshed after a removal.

A directory ``destroy`` removes takes no pool with it: the pool stays
defined, and active, on a directory that is gone. While boxman looked the
pool of a workdir up by the workdir's basename, the next workdir of that
basename got a ``<basename>-<n>`` pool from virt-install instead, which
leaked the same way (#277). So ``destroy`` retires the pools on the
directories it removed (:func:`retire_pool`): they are stopped and
undefined, never deleted with ``pool-delete``, which removes the directory
itself. And the pool of a workdir is found by its target now, and named
after the project and the cluster (:func:`workdir_pool_name`).
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from boxman import log

from .commands import LibVirtCommandBase, VirshCommand

#: a UUID, as ``virsh`` prints a domain's or a pool's
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                   re.IGNORECASE)


@dataclass(frozen=True)
class Pool:
    """A storage pool, as libvirt described it when it was read
    (:func:`read_pools`)."""

    name: str
    uuid: str
    #: ``dir``, ``netfs``, ``rbd``, ...
    type: str
    #: its target directory, spelled as libvirt holds it; ``None`` for a
    #: pool with none (RBD, say)
    target: str | None
    active: bool
    persistent: bool


def _listed(virsh, *flags: str) -> list[str] | None:
    """What ``virsh pool-list *flags*`` prints, one name or UUID a line
    (padded with blanks under ``--all`` on libvirt 10), or ``None`` when it
    cannot be listed."""
    listing = virsh.execute("pool-list", *flags, warn=True)
    if not listing.ok:
        return None
    return [line.strip() for line in (listing.stdout or "").splitlines()
            if line.strip()]


def _described(xml: str) -> tuple[str, str, str | None] | None:
    """``(uuid, type, target)`` of a pool from its ``pool-dumpxml``, or
    ``None`` when *xml* does not describe a pool."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    uuid = (root.findtext("uuid") or "").strip()
    kind = root.get("type")
    if root.tag != "pool" or not uuid or not kind:
        return None
    return uuid, kind, root.findtext("./target/path") or None


def read_pools(virsh) -> list[Pool] | None:
    """
    Every storage pool libvirt has, active or not, persistent or transient:
    ``pool-list --all --name``, ``pool-list --name`` (the active ones),
    ``pool-list --all --transient --name`` and each one's ``pool-dumpxml``.

    Fails closed: ``None`` when any of it cannot be read, a pool undefined
    between the listing and its description included. A caller deciding
    which pools to retire must not decide on part of them.

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).
    """
    every = _listed(virsh, "--all", "--name")
    active = _listed(virsh, "--name")
    transient = _listed(virsh, "--all", "--transient", "--name")
    if every is None or active is None or transient is None:
        return None
    pools = []
    for name in every:
        dumped = virsh.execute("pool-dumpxml", name, warn=True)
        described = _described(dumped.stdout or "") if dumped.ok else None
        if described is None:
            return None
        uuid, kind, target = described
        pools.append(Pool(name=name, uuid=uuid, type=kind, target=target,
                          active=name in active,
                          persistent=name not in transient))
    return pools


def _at_or_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def pools_under(pools: Iterable[Pool], trees: Iterable[str]) -> list[Pool]:
    """
    The directory pools of *pools* whose target is at or under one of
    *trees*, the directories a ``destroy`` is about to remove. Asked before
    they go: a target counts by where it resolves to
    (``os.path.realpath(..., strict=True)``), so a symlink in a tree that
    leads out of it does not bring the pool on its far end in, and a target
    elsewhere that leads into a tree does.

    A target already gone (a retried ``destroy`` removed it the first time)
    counts by its spelling, normalized, under a tree as configured or as it
    resolves. One that cannot be resolved for any other reason (a directory
    on the way that cannot be searched, a symlink loop) is not known to be
    under any; neither is one that is not absolute, nor a pool of another
    type: an RBD or a ``netfs`` pool is not a directory boxman removes.

    Args:
        pools: The pools (:func:`read_pools`).
        trees: Absolute paths of the directories to be removed.
    """
    resolved = {os.path.realpath(tree) for tree in trees}
    spelled = resolved | {os.path.normpath(tree) for tree in trees}
    found = []
    for pool in pools:
        if (pool.type != "dir" or not pool.target
                or not os.path.isabs(pool.target)):
            continue
        try:
            where, roots = os.path.realpath(pool.target, strict=True), resolved
        except FileNotFoundError:
            where, roots = os.path.normpath(pool.target), spelled
        except OSError:
            continue
        if any(_at_or_under(where, root) for root in roots):
            found.append(pool)
    return found


def domain_pool_refs(virsh) -> dict[str, list[str]] | None:
    """
    The storage pools that domain definitions name, each with the domains
    naming it: a ``<disk type='volume'>`` whose ``<source pool=...>`` is
    it, in the live or the persistent definition of any domain, running or
    not. Once such a pool is gone, that domain cannot start, or attach the
    disk again.

    Fails closed: ``None`` when the domains cannot be listed, or a
    definition cannot be read (that of a domain undefined meanwhile
    included).

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).

    Returns:
        ``{pool name: [domain, ...]}``, or ``None``.
    """
    listing = virsh.execute("list", "--all", "--uuid", "--name", warn=True)
    running = virsh.execute("list", "--uuid", warn=True)
    if not listing.ok or not running.ok:
        return None
    domains = []
    for line in (listing.stdout or "").splitlines():
        uuid, _, name = line.strip().partition(" ")
        if not uuid:
            continue
        if not _UUID.fullmatch(uuid) or not name.strip():
            return None
        domains.append((uuid, name.strip()))
    live = {line.strip() for line in (running.stdout or "").splitlines()
            if line.strip()}
    refs: dict[str, list[str]] = {}
    for uuid, name in domains:
        # a shut-off domain's live definition is its persistent one
        for flags in ((("--inactive",), ()) if uuid in live
                      else (("--inactive",),)):
            dumped = virsh.execute("dumpxml", *flags, uuid, warn=True)
            if not dumped.ok:
                return None
            try:
                root = ET.fromstring(dumped.stdout or "")
            except ET.ParseError:
                return None
            for disk in root.iterfind("./devices/disk[@type='volume']"):
                source = disk.find("source")
                pool = None if source is None else source.get("pool")
                if pool and name not in refs.setdefault(pool, []):
                    refs[pool].append(name)
    return refs


def _gone(virsh, uuid: str) -> bool:
    """Whether no pool has *uuid* any more: ``pool-list --all --uuid``
    could be read, and does not list it."""
    listed = _listed(virsh, "--all", "--uuid")
    return listed is not None and uuid not in listed


def retire_pool(virsh, pool: Pool) -> str | None:
    """
    Stop *pool* and forget it: ``pool-destroy`` if it is active, then
    ``pool-undefine`` if it is persistent, each by its UUID, which a pool
    defined since under the same name does not share. Never
    ``pool-delete``, which removes the directory itself. The caller has
    established that the directory is gone already, and that no domain
    names the pool (:func:`domain_pool_refs`).

    The pool is described again first, and retired only if it is still
    what *pool* says: the same type, on the same target. One gone meanwhile
    (undefined by someone else, or a transient pool stopped) counts as
    retired.

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).
        pool: The pool, as :func:`read_pools` read it.

    Returns:
        ``None`` once it is retired, else why it was not, or not wholly. A
        failed ``pool-destroy`` leaves it active and defined: no undefine
        is tried over a pool still running. A failed ``pool-undefine``
        leaves it stopped but defined.
    """
    dumped = virsh.execute("pool-dumpxml", pool.uuid, warn=True)
    if not dumped.ok:
        if _gone(virsh, pool.uuid):
            return None
        return (f"it could not be described again: "
                f"{(dumped.stderr or '').strip()}")
    now = _described(dumped.stdout or "")
    if now != (pool.uuid, pool.type, pool.target):
        return ("it is no longer what it was when the directories were "
                "read (its description changed meanwhile)")
    active = _listed(virsh, "--uuid")
    transient = _listed(virsh, "--all", "--transient", "--uuid")
    if active is None or transient is None:
        return "whether it is active or persistent could not be read"
    if pool.uuid in active:
        stopped = virsh.execute("pool-destroy", pool.uuid, warn=True)
        if not stopped.ok:
            if _gone(virsh, pool.uuid):
                return None
            return (f"pool-destroy failed, so it is still active and "
                    f"defined: {(stopped.stderr or '').strip()}")
    if pool.uuid not in transient:
        undefined = virsh.execute("pool-undefine", pool.uuid, warn=True)
        if not undefined.ok:
            if _gone(virsh, pool.uuid):
                return None
            return (f"pool-undefine failed, so it is stopped but still "
                    f"defined: {(undefined.stderr or '').strip()}")
    return None


def autostarted_pools(virsh) -> set[str] | None:
    """The names of the pools set to start with the host (``pool-list
    --all --autostart --name``), or ``None`` when they cannot be listed."""
    listed = _listed(virsh, "--all", "--autostart", "--name")
    return None if listed is None else set(listed)


def refresh_pools_holding(virsh, paths: Iterable[str]) -> list[str]:
    """
    Refresh every active pool whose target directory held one of *paths*.

    Best effort: a pool that cannot be listed or refreshed is named in a
    warning, never raised — the files are already gone by now.

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).
        paths: Files that were removed.

    Returns:
        The names of the pools refreshed.
    """
    directories = {os.path.realpath(os.path.dirname(path)) for path in paths}
    if not directories:
        return []
    listing = virsh.execute("pool-list", "--name", warn=True)
    if not listing.ok:
        log.warning(
            f"could not list the storage pools to refresh after removing "
            f"files in {', '.join(sorted(directories))}: "
            f"{(listing.stderr or '').strip()}")
        return []
    refreshed = []
    for pool in (line.strip() for line in listing.stdout.splitlines()):
        if not pool:
            continue
        dumped = virsh.execute("pool-dumpxml", pool, warn=True)
        try:
            target = (ET.fromstring(dumped.stdout).findtext("./target/path")
                      if dumped.ok else None)
        except ET.ParseError:
            target = None
        if target is None:
            log.warning(f"could not read the target of storage pool {pool}; "
                        f"it was not refreshed")
            continue
        if os.path.realpath(target) not in directories:
            continue
        result = virsh.execute("pool-refresh", pool, warn=True)
        if result.ok:
            refreshed.append(pool)
        else:
            log.warning(
                f"could not refresh storage pool {pool} after removing files "
                f"from it: {(result.stderr or '').strip()}")
    return refreshed


def ensure_pool_on(virsh, directory: str, name: str) -> str | None:
    """
    An active storage pool on *directory*, for the chain reads that find a
    file there through libvirt (#221): the one already on it, under
    whatever name — started if it is not — else a new directory pool
    *name*, started and set to autostart.

    A pool named *name* on another directory is never taken for it: a
    workdir ``…/ws/web`` and an overlay directory ``…/ov/web`` share a
    basename. One is on it when its target is spelled as *directory* is,
    once normalized — the chain reads find the pool on a file's directory
    by that spelling, and libvirt a volume by its path (#221), so a pool on
    the same directory under another name, a symlink or a bind mount,
    serves neither — and is that directory by identity, ``(st_dev,
    st_ino)``: spelled alike, ``hidden/link/../../ov`` can be another
    directory than ``ov``, and one that cannot be looked up is not taken
    for it. With *name* taken -- by a pool on this directory under another
    path, or on another directory, as when a cluster's disk_snapshot_dir
    moved with a pool still on the old one, which is left as it is -- the
    first free ``<name>_<n>`` is defined instead.

    Best effort: what stops it is named in a warning, never raised.

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).
        directory: The directory the pool must be on.
        name: The name of the pool to define when none is on it.

    Returns:
        The pool's name, or ``None`` when there is none on *directory*.
    """
    where = f"could not see to a storage pool on {directory}"
    try:
        st = os.stat(directory)
    except OSError as exc:
        log.warning(f"{where}: it could not be looked up ({exc})")
        return None
    target = (st.st_dev, st.st_ino)
    listing = virsh.execute("pool-list", "--all", "--name", warn=True)
    if not listing.ok:
        log.warning(f"{where}: the pools could not be listed: "
                    f"{(listing.stderr or '').strip()}")
        return None
    names = [line.strip() for line in listing.stdout.splitlines()
             if line.strip()]
    for pool in names:
        dumped = virsh.execute("pool-dumpxml", pool, warn=True)
        try:
            path = (ET.fromstring(dumped.stdout).findtext("./target/path")
                    if dumped.ok else None)
        except ET.ParseError:
            path = None
        # one with no local directory (RBD, say) is not on it; one that
        # cannot be read makes the definition below fail, if it is
        if path is None:
            continue
        try:
            on = os.stat(path)
        except OSError:
            continue      # not known to be on it
        if (on.st_dev, on.st_ino) != target:
            continue
        if os.path.normpath(path) != os.path.normpath(directory):
            continue      # on it under another path: no lookup finds it
        active = virsh.execute("pool-list", "--name", warn=True)
        if active.ok and pool in (line.strip()
                                  for line in active.stdout.splitlines()):
            return pool
        started = virsh.execute("pool-start", pool, warn=True)
        if not started.ok:
            log.warning(f"{where}: pool {pool} is on it but could not be "
                        f"started: {(started.stderr or '').strip()}")
            return None
        return pool
    if name in names:
        # taken by a pool not on it as spelled, which stays as it is
        taken, n = name, 2
        while f"{taken}_{n}" in names:
            n += 1
        name = f"{taken}_{n}"
    for verb in ("pool-define-as", "pool-start"):
        args = ((name, "dir", "--target", directory)
                if verb == "pool-define-as" else (name,))
        result = virsh.execute(verb, *args, warn=True)
        if not result.ok:
            log.warning(f"{where}: {verb} {name} failed: "
                        f"{(result.stderr or '').strip()}")
            return None
    autostart = virsh.execute("pool-autostart", name, warn=True)
    if not autostart.ok:
        log.warning(f"storage pool {name} on {directory} will not start with "
                    f"the host: {(autostart.stderr or '').strip()}")
    return name


#: what no pool name boxman gives may hold: libvirt refuses a ``/`` and a
#: newline in one, a NUL cannot be passed to ``virsh`` at all, and any other
#: control character would not be read back as written from ``pool-list``
_UNFIT_IN_POOL_NAME = re.compile(r"[/\x00-\x1f\x7f]")

#: the longest pool name boxman gives, in bytes. libvirt keeps a persistent
#: pool as ``/etc/libvirt/storage/<name>.xml``, and a file name has at most
#: 255; :func:`ensure_pool_on` may add ``_<n>`` to it
POOL_NAME_MAX_BYTES = 200


def workdir_pool_name(project: str, cluster: str) -> str:
    """
    The name of the storage pool boxman defines on *cluster*'s workdir:
    ``bprj__<project>__bprj_<cluster>_workdir``, as the cluster's domains
    and its ``_disk_snapshots`` pool are named. Two workdirs of one basename
    -- every project's ``cluster_1`` -- no longer ask for the same pool, and
    a pool of that name already on another directory is never taken for
    this one (#277).

    When that cannot be a pool's name -- a ``/`` or a control character in
    *project* or *cluster*, or longer than :data:`POOL_NAME_MAX_BYTES` --
    ``bprj__<digest>_workdir``, *digest* the first 16 hex digits of the
    SHA-256 of ``<project>/<cluster>``: the same for the same cluster on
    every run, and still a ``bprj__`` name.

    Args:
        project: The project's name, as in conf.yml.
        cluster: The cluster's name, as under ``clusters:``.
    """
    name = f"bprj__{project}__bprj_{cluster}_workdir"
    encoded = name.encode("utf-8", "surrogatepass")
    if (_UNFIT_IN_POOL_NAME.search(name) is None
            and len(encoded) <= POOL_NAME_MAX_BYTES):
        return name
    digest = hashlib.sha256(
        f"{project}/{cluster}".encode("utf-8", "surrogatepass")).hexdigest()
    return f"bprj__{digest[:16]}_workdir"


def set_autostart(virsh, name: str, directory: str) -> bool:
    """
    Set the pool *name*, on *directory*, to start with the host, unless it
    does already (:func:`autostarted_pools`). :func:`ensure_pool_on` sets
    it only on a pool it defines and starts in one go: one whose
    ``pool-start`` failed then, or whose ``pool-autostart`` did, is found
    and started by a later run, but stays down after a reboot until then.

    Best effort: a pool that cannot be set is named in a warning, never
    raised.

    Args:
        virsh: Command executor with an ``execute`` method (a
            :class:`VirshCommand`).
        name: The pool.
        directory: Its target, for the warning.

    Returns:
        Whether it starts with the host now.
    """
    autostarted = autostarted_pools(virsh)
    if autostarted is not None and name in autostarted:
        return True
    result = virsh.execute("pool-autostart", name, warn=True)
    if not result.ok:
        log.warning(f"storage pool {name} on {directory} will not start with "
                    f"the host: {(result.stderr or '').strip()}")
        return False
    return True


class PoolsOnTrees:
    """
    The storage pools on the trees ``destroy`` removes, read before the
    removal and retired after it, as the manager did, on one session
    (*session*): its connection, its absence probe and the commands it
    gives as advice.
    """

    def __init__(self, session):
        self.session = session
        self.logger = session.logger

    def _pools_on_trees(self, trees: list[str]) -> list[Pool]:
        """
        The pools of the session's connection on *trees*
        (:func:`pools_under`); none, after a warning, when they cannot be
        read.
        """
        session = self.session
        pools = read_pools(
            VirshCommand(provider_config=session.provider_config))
        if pools is None:
            self.logger.warning(
                f"could not read libvirt's storage pools, so none on "
                f"{', '.join(trees)} is removed along with it; find the "
                f"ones left on a directory that is gone with `boxman "
                f"storage pools --stale`, and remove them with `boxman "
                f"storage pools --prune POOL`, or by hand with "
                f"`{session.virsh_invocation('pool-destroy', 'POOL')}` "
                f"(if it is active), then "
                f"`{session.virsh_invocation('pool-undefine', 'POOL')}`")
            return []
        return pools_under(pools, trees)

    def _retire_pools_on_removed_dirs(self, pools: list[Pool]) -> None:
        """
        Step 6c of ``destroy``: retire each storage pool found on the trees
        steps 5 and 6 removed (:meth:`_pools_on_trees`) whose target is now
        confirmed gone (``LibVirtSession.path_absent``) and that no domain
        names in a volume disk (:func:`domain_pool_refs`, read only once a
        target is gone). The pool is stopped and undefined, never deleted
        (:func:`retire_pool`), whatever its name: boxman's, or one
        virt-install defined as ``<basename>-<n>`` because boxman's name for
        it was taken by a pool on another directory (#277).

        A pool whose directory stays is kept: a file another domain uses was
        kept in it, and the in-use scan reads root-owned files through the
        pool on their directory (#221). Nothing here fails ``destroy``: a
        pool that is not retired is named in a warning, with the commands
        that retire it by hand.
        """
        session = self.session
        gone = []
        for pool in pools:
            if session.path_absent(pool.target):
                gone.append(pool)
            else:
                self.logger.info(
                    f"kept storage pool {pool.name}: its directory "
                    f"{pool.target} is not confirmed gone")
        if not gone:
            return
        virsh = VirshCommand(provider_config=session.provider_config)
        refs = domain_pool_refs(virsh)
        for pool in gone:
            if refs is None:
                why = "which domains use it could not be read"
            elif pool.name in refs:
                why = (f"{', '.join(refs[pool.name])} name(s) it in a "
                       f"volume disk")
            else:
                why = retire_pool(virsh, pool)
                if why is None:
                    self.logger.info(
                        f"removed storage pool {pool.name}: its "
                        f"directory {pool.target} is gone")
                    continue
            self.logger.warning(
                f"left storage pool {pool.name} in place, although its "
                f"directory {pool.target} is gone: {why}. Once nothing "
                f"needs it, remove it with `boxman storage pools "
                f"--prune {pool.name}`, or by hand with "
                f"`{session.virsh_invocation('pool-destroy', pool.name)}`"
                f" (if it is active), then "
                f"`{session.virsh_invocation('pool-undefine', pool.name)}`")


#: what the probe in :meth:`PoolGates._target_status` prints for a
#: target directory that is there
_THERE = "boxman-pool-target-there"


class PoolGates:
    """
    The gates ``storage pools --prune`` retires a pool by, as the manager
    had them: a directory pool whose target is confirmed gone, through
    *session*'s absence probe, and that no domain names in a volume disk.
    """

    def __init__(self, session):
        self.session = session

    @staticmethod
    def _stale(pool: Pool, status: dict[str, str]) -> bool:
        """A directory pool whose target is confirmed gone."""
        return pool.type == "dir" and status[pool.name] == "gone"

    def _target_status(self, pools: list[Pool]) -> dict[str, str]:
        """
        ``there``, ``gone`` or ``unknown`` for each pool's target, by name
        (``-`` for a pool with none). ``gone`` is the absence probe
        ``destroy`` retires a pool by (``LibVirtSession.path_absent``);
        ``there`` a directory, asked through the same runtime wrapper and
        never with ``sudo``. Anything else proves neither: a directory on
        the way the probe cannot search, or a target that is not a
        directory, or not normalized.
        """
        session = self.session
        probe = LibVirtCommandBase(override_config_use_sudo=False,
                                   provider_config=session.provider_config)
        status = {}
        for pool in pools:
            if not pool.target:
                status[pool.name] = "-"
            elif session.path_absent(pool.target):
                status[pool.name] = "gone"
            else:
                quoted = shlex.quote(pool.target)
                there = probe.execute_shell(
                    f"if [ -d {quoted} ]; then echo {_THERE}; fi", warn=True)
                status[pool.name] = (
                    "there" if there.ok
                    and (there.stdout or "").strip() == _THERE else "unknown")
        return status

    @staticmethod
    def _not_prunable(pool: Pool, status: dict[str, str],
                      refs: dict[str, list[str]]) -> str | None:
        """Why *pool* may not be pruned, or ``None``."""
        if pool.type != "dir":
            return f"it is a {pool.type} pool, not a directory pool"
        state = status[pool.name]
        if state == "there":
            return f"its directory {pool.target} is still there"
        if state != "gone":
            return (f"whether its directory {pool.target} is gone cannot be "
                    f"told (a directory on the way cannot be searched, or "
                    f"the path is not normalized)")
        if pool.name in refs:
            return (f"{', '.join(refs[pool.name])} name(s) it in a volume "
                    f"disk")
        return None
