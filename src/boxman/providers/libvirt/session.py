import base64
import binascii
import hashlib
import json
import os
import re
import shlex
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Collection
from multiprocessing import Lock, Process, Queue
from multiprocessing.sharedctypes import RawArray
from typing import Any
from xml.etree import ElementTree as ET

from boxman import log
from boxman.exceptions import (
    ConfigError,
    ImageImportError,
    NetworkError,
    ProvisionError,
)
from boxman.utils.shell import interrupt_on_signals, stop_workers

from ..session_base import SessionConfigMixin
from . import net_reconcile, read_cache
from .cdrom import CDROMManager, cdroms_awaiting_boot, explicit_cdrom_targets
from .clone_vm import CloneVM
from .commands import LibVirtCommandBase, VirshCommand
from .destroy_vm import DestroyVM, shutdown_and_wait
from .disk import DiskManager
from .disk_cleanup import (
    RECORDED_KEPT,
    FilesInUse,
    ScanFailure,
    record_scan_failure,
)
from .disk_ownership import DiskRecord, detach_disk, forget_disk, read_disk_records
from .guest_clock import DEFAULT_WAIT_S, WAIT_KEY, parse_wait, set_guest_clock
from .import_image import ImageImporter
from .install_media import InstallMediaOutcome, eject_finished_install_media
from .iso_boot_vm import IsoBootVM
from .net import Network, NetworkInterface
from .scan_pool import InOrder, OnceEach, scan_workers
from .shared_folder import SharedFolderManager
from .snapshot import SnapshotManager
from .snapshot_prune import (
    SAVE_HEADER_READ,
    Held,
    References,
    SnapshotRecord,
    is_qcow2_file,
    save_image_owner,
    save_image_xml,
)
from .storage import StorageManager
from .storage_pools import ensure_pool_on, refresh_pools_holding
from .virsh_edit import VirshEdit
from .virsh_parse import (
    LOCAL_SOURCE_TYPES,
    REMOTE_SOURCE_TYPES,
    DomblkRow,
    parse_domblklist,
    parse_domblklist_strict,
    parse_domifaddr,
    parse_domiflist,
)

#: what :func:`_absence_probe` prints once it has established that a path
#: has no directory entry at all
_ABSENT = "boxman-source-absent"

#: what :func:`_absence_probe` prints once it has established that a path
#: has one
_PRESENT = "boxman-source-present"


class _NamedOnce:
    """
    Which in-use scan failures this command has warned of already
    (:meth:`LibVirtSession._name_blocker`), by a 64-bit hash of the warning.

    Kept in anonymous shared memory made when this module is imported, so
    the processes the command forks afterwards -- a teardown's per-VM
    workers (``_run_parallel``) -- share it with it and with each other: a
    cause is warned of once per command, not once per worker and again by
    the workspace removal. Under a ``spawn`` or ``forkserver`` start method
    a worker imports this module anew and shares nothing: once per process,
    then. When every slot is taken, or the shared memory cannot be had, a
    warning is given again rather than never.
    """

    SLOTS = 256

    def __init__(self) -> None:
        try:
            self._hashes = RawArray('Q', self.SLOTS)
            self._lock = Lock()
        except OSError:
            self._hashes = None
            self._lock = threading.Lock()
            self._local: set[int] = set()

    @staticmethod
    def _key(message: str) -> int:
        digest = hashlib.blake2b(message.encode(), digest_size=8).digest()
        return int.from_bytes(digest, "big") or 1

    def first(self, message: str) -> bool:
        """Whether *message* is given here for the first time, recording
        it."""
        key = self._key(message)
        with self._lock:
            if self._hashes is None:
                seen = key in self._local
                self._local.add(key)
                return not seen
            for slot in range(self.SLOTS):
                held = self._hashes[slot]
                if held == key:
                    return False
                if held == 0:
                    self._hashes[slot] = key
                    return True
        return True

    def clear(self) -> None:
        """Forget every message (a test's fresh start)."""
        with self._lock:
            if self._hashes is None:
                self._local.clear()
            else:
                for slot in range(self.SLOTS):
                    self._hashes[slot] = 0


#: the in-use scan failures this command has warned of (:class:`_NamedOnce`)
_NAMED = _NamedOnce()


#: a domain's UUID, as ``virsh list --uuid`` prints it
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                   re.IGNORECASE)


def _listed_domains(output: str) -> list[tuple[str, str]] | None:
    """
    The ``(name, uuid)`` of every domain ``virsh list --uuid --name``
    printed in *output* — one ``<uuid> <name>`` line each, and a blank
    line to end them on libvirt 10; blanks around a name are not part of
    it — in the order listed, the UUID in lower case; ``None`` when a line
    is not one.
    """
    listed = []
    for line in output.splitlines():
        uid, _, name = line.strip().partition(" ")
        if not uid:
            continue
        name = name.strip()
        if not _UUID.fullmatch(uid) or not name:
            return None
        listed.append((name, uid.lower()))
    return listed


class _DomainGoneError(Exception):
    """A domain went away during the in-use scan: what it uses could not
    be told, and a listing taken since names neither it nor its UUID
    (:meth:`LibVirtSession._raise_if_gone`)."""


class _DomainRenamedError(Exception):
    """A domain was renamed during the in-use scan: what it uses could not
    be told, and a listing taken since names its UUID under another name,
    :attr:`name` (:meth:`LibVirtSession._raise_if_gone`)."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class _ScanFailedError(Exception):
    """What a domain uses could not be told during the in-use scan, for
    the reason :attr:`failure` gives. Raised where the read failed, in
    whichever thread read it, and said once, by the scan
    (:meth:`LibVirtSession.disk_paths_in_use`)."""

    def __init__(self, failure: ScanFailure):
        super().__init__(str(failure))
        self.failure = failure


#: what a domain that went away during a scan holds: nothing
_GONE = object()


def _merge_in_use(into: FilesInUse, found: FilesInUse) -> None:
    """Add what one domain uses, *found*, to a scan's map *into*, by path
    and by identity, without replacing what a domain listed before it was
    credited with: merged in listing order, each file keeps the first."""
    for path, owner in found.items():
        into.setdefault(path, owner)
    for identity, owner in found.identities.items():
        into.identities.setdefault(identity, owner)


def _live_disks(domain: ET.Element, source: str) -> list[ET.Element]:
    """Every ``<disk>`` of a domain definition whose own ``<source>``
    names *source* (its ``file`` or ``dev``): libvirt lets two read-only
    disks share one, and a block job run on either."""
    return [disk for disk in domain.findall("./devices/disk")
            if (own := disk.find("source")) is not None
            and source in (own.get("file"), own.get("dev"))]


def _backing_store_files(disk: ET.Element) -> tuple[list[str] | None, str]:
    """
    The local files below *disk*'s own image, as libvirt records its
    backing chain in a live definition: nested ``<backingStore>`` levels,
    ended by an empty ``<backingStore/>``. A ``file`` or ``block`` level
    names a file; a ``network`` one names nothing local.

    Returns:
        ``(paths, "")``, or ``(None, why)`` when the files cannot be told:
        no ``<backingStore>`` at all (libvirt recorded no chain), a chain
        recorded only in part, a level of another type, or a ``<mirror>``
        (a block job holds more files than the chain shows).
    """
    if disk.find("mirror") is not None:
        return None, "a block job runs on it, holding more than its chain"
    level = disk.find("backingStore")
    if level is None:
        return None, "libvirt records no backing chain for it"
    files: list[str] = []
    while level.attrib or len(level):
        kind = level.get("type")
        if kind in ("file", "block"):
            source = level.find("source")
            path = (None if source is None
                    else source.get("file" if kind == "file" else "dev"))
            if not path:
                return None, f"a {kind} level of its chain names no file"
            files.append(path)
        elif kind != "network":
            return None, f"its chain holds a {kind or 'typeless'} level"
        nested = level.find("backingStore")
        if nested is None:
            return None, "libvirt records its backing chain only in part"
        level = nested
    return files, ""


def _absence_probe(path: str) -> str:
    """
    The shell probe behind :meth:`LibVirtSession._probe_source`, for an
    absolute, normalised *path*.

    It prints :data:`_PRESENT` when *path* has a directory entry: it can be
    looked up (``-e`` follows a symlink, so ``-L`` catches a dangling one),
    or its name is listed in its directory. It prints :data:`_ABSENT` only
    when there is none. The nearest ancestor that can be looked up must be
    a directory the probe can search, and then either it can read it and
    the next name on the way to *path* is not in its listing, or it cannot
    and looking that name up fails with ENOENT (:func:`_enoent_probe`).
    Anything else prints nothing: one on the way that is not a directory,
    a listing that failed, a lookup that failed otherwise, or a directory
    on the way whose name is listed but that cannot be looked up.

    A lookup that fails is not, of itself, a missing file. Root is refused
    a user's FUSE mount that was not mounted with ``allow_root``, and
    anyone can be refused by an LSM or a network filesystem, though the
    name is there: EACCES, where a missing name gives ENOENT. The listing
    is ``find``'s, matching the name literally (``\\``, ``*``, ``?`` and
    ``[`` escaped, in the C locale). A name it prints is listed, whatever
    else failed; a listing without it proves absence only when ``find``
    succeeded, as it does not on an entry it cannot look up (that FUSE
    mount). A directory it may search and not read is not listed (mode
    0711, as ``/var/lib/libvirt/images`` often is), and only ENOENT proves
    absence there.
    """
    def exists(p: str) -> str:
        return f"[ -e {shlex.quote(p)} ] || [ -L {shlex.quote(p)} ]"

    steps = [f"if {exists(path)}; then echo {_PRESENT}; exit 0; fi"]
    child = path
    while (parent := os.path.dirname(child)) != child:
        quoted = shlex.quote(parent)
        name = re.sub(r"([\\*?\[])", r"\\\1", os.path.basename(child))
        # a listed name that cannot be looked up: there, if it is *path*;
        # a directory on the way, which may or may not hold it, otherwise
        listed = f"echo {_PRESENT}" if child == path else ":"
        steps.append(
            f"if {exists(parent)}; then "
            f"if [ -d {quoted} ] && [ -x {quoted} ]; then "
            f"if [ -r {quoted} ]; then "
            f"found=$(LC_ALL=C find {shlex.quote(os.path.join(parent, '.'))} "
            f"-mindepth 1 -maxdepth 1 -name {shlex.quote(name)} -print "
            f"2>/dev/null); listing=$?; "
            f"if [ -n \"$found\" ]; then {listed}; "
            f"elif [ \"$listing\" -eq 0 ]; then echo {_ABSENT}; fi; "
            f"else {_enoent_probe(child)}; fi; "
            f"fi; exit 0; fi")
        child = parent
    return "; ".join(steps)


#: how ``stat`` ends what it says of a lookup that failed with ENOENT, in
#: the C locale: strerror's text, last
_ENOENT = ": No such file or directory"


def _enoent_probe(path: str) -> str:
    """
    The part of :func:`_absence_probe` that prints :data:`_ABSENT` only
    when looking *path* up (``stat``, which does not follow a final
    symlink) fails with ENOENT: ``stat`` fails, and what it says ends with
    :data:`_ENOENT`. The name comes before strerror's text, quoted, so no
    name can end it. EACCES (a FUSE mount root is refused), ENOTDIR,
    ENAMETOOLONG, any other failure, or none, prints nothing.
    """
    return (f"why=$(LC_ALL=C stat -- {shlex.quote(path)} 2>&1 >/dev/null); "
            f"if [ $? -ne 0 ]; then case \"$why\" in "
            f"*{shlex.quote(_ENOENT)}) echo {_ABSENT};; esac; fi")


def _probe_answer(result) -> str:
    """What an absence probe that ran told: :data:`_ABSENT`,
    :data:`_PRESENT`, or ``""`` when it could not tell, or did not run."""
    answer = (result.stdout or "").strip() if result.ok else ""
    return answer if answer in (_ABSENT, _PRESENT) else ""


def _command_error(result) -> str:
    """
    Why a command failed, in short: the last line it printed to stderr --
    without ``qemu-img: `` before it, or the second ``Could not open
    '<file>': `` qemu-img repeats before its reason -- or its exit status
    when it printed nothing there.
    """
    lines = [line.strip() for line in (result.stderr or "").splitlines()
             if line.strip()]
    if not lines:
        return f"exit status {result.return_code}"
    line = lines[-1].removeprefix("qemu-img: ")
    return re.sub(r"(Could not open '[^']*': )\1", r"\1", line)


#: what :func:`_unreadable_probe` prints once it has established that a
#: path exists and that whoever the probe runs as may not read it
_UNREADABLE = "boxman-source-unreadable"

#: how many times, and how many seconds apart, ``snapshot prune``'s scan
#: asks a running domain which job it runs before it fails
#: (:meth:`LibVirtSession._hold_backup_jobs`)
_JOB_ATTEMPTS = 3
_JOB_RETRY_DELAY = 1.0

#: the most layers :meth:`LibVirtSession._libvirt_backing_chain` follows —
#: far more than any chain boxman builds (a disk under its snapshot
#: overlays), so a deeper one is taken for a loop that names its layers
#: differently each time round, and fails closed
_MAX_CHAIN_DEPTH = 256


def _unreadable_probe(path: str) -> str:
    """
    The shell probe behind :meth:`LibVirtSession._source_unreadable`: it
    prints :data:`_UNREADABLE` only when *path* exists (``-e`` follows a
    symlink) and whoever it runs as may not read it (``-r``).
    """
    quoted = shlex.quote(path)
    return (f"if [ -e {quoted} ] && [ ! -r {quoted} ]; then "
            f"echo {_UNREADABLE}; fi")


def _pool_named(output: str) -> str | None:
    """The pool ``virsh vol-pool`` printed — one name, then a blank line on
    libvirt 10.0 — or ``None`` when *output* is not exactly one name."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[0] if len(lines) == 1 else None


def _volume_image(xml: str, path: str) -> dict | None:
    """
    One layer of a backing chain, from ``virsh vol-dumpxml`` of *path*, as
    ``qemu-img info --output=json`` names it: ``filename`` and ``format``,
    and ``full-backing-filename`` when it is built on another image.

    libvirt describes one level (libvirt 10.0): the volume's ``<target>`` —
    its path and format — and, for an image built on another, a
    ``<backingStore>`` naming that file by its absolute path, even when the
    image names it relative to itself.

    Returns:
        The layer, or ``None`` when *xml* does not describe *path*: it does
        not parse, is not a volume, has another target path or no format,
        or holds a ``<backingStore>`` that names no file.
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    fmt = next((element.get("type")
                for element in root.iterfind("./target/format")), None)
    if (root.tag != "volume" or root.findtext("./target/path") != path
            or not fmt):
        return None
    image = {"filename": path, "format": fmt}
    backing = root.find("./backingStore")
    if backing is not None:
        below = backing.findtext("path")
        if not below:
            return None
        image["full-backing-filename"] = below
    return image


class _ChainReads:
    """
    The backing-chain reads of one host-wide in-use scan
    (:meth:`LibVirtSession.disk_paths_in_use`) or of one
    :meth:`LibVirtSession.backing_chains` call: the command wrapper
    ``qemu-img`` runs through, the one the readability probe runs through
    (the same, never with ``sudo``: it asks whether the user may read a
    file, and only where ``qemu-img`` ran without it), ``virsh``, and the
    pools' target directories (:meth:`pool_on`), read at most once, and
    only when a file is found in no pool — a map gone stale meanwhile can
    only make a read fail closed.

    No pool refresh is shared here: libvirt describes a file as its pool
    last saw it, and a source whose image is rebased after another source's
    chain was read must not be read from that refresh (#221 review R1). Each
    chain read through libvirt refreshes the pools it reads, once each
    (:meth:`LibVirtSession._libvirt_backing_chain`).

    The scan's domains are read side by side (:mod:`.scan_pool`), all
    through one of these: the command wrappers keep no state between
    commands, and the pools' targets are read under a lock, by the first
    thread to need them, and only once.
    """

    #: :attr:`_pool_targets` before the pools were first read
    _UNREAD = object()

    def __init__(self, provider_config: dict[str, Any]) -> None:
        self.cmd = LibVirtCommandBase(provider_config=provider_config)
        self.probe = LibVirtCommandBase(override_config_use_sudo=False,
                                        provider_config=provider_config)
        self.virsh = VirshCommand(provider_config=provider_config)
        #: target directory -> active pool, ``None`` when they cannot be told
        self._pool_targets: Any = self._UNREAD
        #: held while the pools' targets are read, the first time only
        self._pool_targets_read = threading.Lock()

    @property
    def sudo(self) -> bool:
        """Whether ``qemu-img`` runs under ``sudo`` here (``use_sudo``, or
        ``qemu-img`` in ``force_sudo_commands``): where the user cannot tell
        whether a source whose chain it could not read is there, it is then
        asked through ``sudo`` (:meth:`LibVirtSession._probe_source`)."""
        return bool(self.cmd.sudo_prefix("qemu-img"))

    def refresh(self, pool: str, refreshed: dict[str, bool]) -> bool:
        """Refresh *pool* unless *refreshed* — one chain's refreshes — holds
        it already; whether that one refresh succeeded."""
        if pool not in refreshed:
            result = self.virsh.execute("pool-refresh", pool, warn=True)
            refreshed[pool] = bool(result.ok)
        return refreshed[pool]

    def pool_of(self, path: str) -> str | None:
        """The pool libvirt lists *path* in (``virsh vol-pool``), or
        ``None``."""
        owner = self.virsh.execute("vol-pool", path, warn=True)
        return _pool_named(owner.stdout or "") if owner.ok else None

    def pool_on(self, directory: str) -> str | None:
        """
        The active pool whose target is *directory*: ``virsh pool-list
        --name`` and every one's ``pool-dumpxml``, read once per scan or
        :meth:`LibVirtSession.backing_chains` call. A pool with no local
        directory (RBD, say) is passed over.

        Several pools whose targets read alike once normalized — a target
        ``x/../ov`` with ``x`` a symlink is not ``ov`` — are told apart by
        identity, ``(st_dev, st_ino)``: the one that is *directory*, if one
        can be told to be.

        Returns:
            Its name, or ``None`` when no active pool is on *directory* or
            that cannot be told: the pools cannot be listed, or one's
            description cannot be read.
        """
        with self._pool_targets_read:
            if self._pool_targets is self._UNREAD:
                self._pool_targets = self._read_pool_targets()
        if self._pool_targets is None:
            return None
        pools = self._pool_targets.get(os.path.normpath(directory), [])
        if len(pools) <= 1:
            return pools[0][0] if pools else None
        try:
            st = os.stat(directory)
        except OSError:
            return None
        for name, target in pools:
            try:
                on = os.stat(target)
            except OSError:
                continue
            if (on.st_dev, on.st_ino) == (st.st_dev, st.st_ino):
                return name
        return None

    def _read_pool_targets(self) -> dict[str, list[tuple[str, str]]] | None:
        """``{normalized target directory: [(pool, its target), ...]}`` of
        every active pool, or ``None`` when any of it cannot be read (see
        :meth:`pool_on`)."""
        listing = self.virsh.execute("pool-list", "--name", warn=True)
        if not listing.ok:
            return None
        targets: dict[str, list[tuple[str, str]]] = {}
        for name in (line.strip() for line in listing.stdout.splitlines()):
            if not name:
                continue
            dumped = self.virsh.execute("pool-dumpxml", name, warn=True)
            if not dumped.ok:
                return None
            try:
                target = ET.fromstring(dumped.stdout).findtext("./target/path")
            except ET.ParseError:
                return None
            if target:
                targets.setdefault(os.path.normpath(target), []).append(
                    (name, target))
        return targets


#: How libvirt spells a domain that is defined but not running. Both
#: spellings appear across virsh versions and output modes.
_SHUT_OFF_STATES = frozenset({'shut off', 'shutoff'})


class LibVirtSession(SessionConfigMixin):
    """
    Live session against the libvirt (KVM/QEMU) backend.

    The config surface (``provider_config`` / ``uri`` / ``use_sudo`` /
    ``update_provider_config``) comes from
    :class:`~boxman.providers.session_base.SessionConfigMixin`; only the
    libvirt-specific defaults and the runtime enrichment are set here.
    """

    provider_key = 'libvirt'
    default_uri = 'qemu:///system'

    def update_provider_config_with_runtime(self) -> None:
        """
        Enrich provider_config with runtime metadata from the manager.
        """
        if self.manager is None:
            return

        # Get the runtime-enriched config from the manager
        enriched = self.manager.get_provider_config_with_runtime(
            self.provider_config
        )
        self.update_provider_config(enriched)

    def import_image(self,
                     manifest_uri: str,
                     vm_name: str,
                     vm_dir: str,
                     manifest_local_path: str | None = None) -> None:
        """
        Import an image into the libvirt storage pool.

        :param manifest_uri: URI of the manifest (file://, http://, https://)
        :param vm_name: Name to assign to the imported VM
        :param vm_dir: Directory for the imported VM
        :param manifest_local_path: optional pre-resolved local path of the
            manifest (passed by the CLI when it already fetched the manifest
            to determine the provider type — avoids a second HTTP request).
        :raises: whatever ImageImporter raises on failure — this never
                 returns a status, so callers must not test one.
        """
        fetched_here = manifest_local_path is None
        if fetched_here:
            # Only the inferred-provider path in app.py translated this; with
            # an explicit --provider the ValueError escaped as a traceback
            # (#164 F1 review).
            try:
                _, manifest_local_path = ImageImporter.load_manifest_from_uri(
                    manifest_uri)
            except ValueError as exc:
                raise ImageImportError(str(exc)) from exc

        try:
            image_importer = ImageImporter(
                manifest_path=manifest_local_path,
                # the defaulting accessor, not manager.config['uri'] --
                # a boxman.yml without a libvirt 'uri' raised KeyError (#164 F1)
                uri=self.uri,
                disk_dir=vm_dir,
                vm_name=vm_name,
                keep_uuid=False,
                # so manifest-relative xml_path / image_path can be resolved
                # against the manifest's own origin (#164 F1)
                manifest_uri=manifest_uri)

            image_importer.import_image()
        finally:
            if fetched_here:
                # a manifest downloaded for this import, which has ended;
                # one the caller fetched is the caller's to remove
                ImageImporter.remove_downloaded_manifest(manifest_local_path)

    def define_network(self,
                       name: str = None,
                       info: dict[str, Any] | None = None,
                       workdir: str | None = None) -> bool:
        """
        Define a network that can be used to be attached to the interfaces of vms.

        Args:
            name: Name of the network
            info: Dictionary containing network configuration
            workdir: Working directory for XML files (resolved to absolute
                     path so it works inside container runtimes)

        Returns:
            True if successful, False otherwise
        """
        # Resolve workdir to an absolute path so it is valid both on the
        # host and inside a bind-mounted docker-compose container.
        if workdir:
            workdir = os.path.abspath(os.path.expanduser(workdir))
            os.makedirs(workdir, exist_ok=True)

        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            manager=self.manager)

        status = network.define_network(file_path=os.path.join(workdir, f'{name}_net_define.xml'))

        return status

    def validate_networks(self, networks: dict[str, Any]) -> None:
        """
        Check networks from their config alone, before anything is made
        (:meth:`Network.validate_config`).

        Args:
            networks: each network's block, by the name its problems are
                reported under (``cluster/network``)

        Raises:
            ConfigError: naming every problem, in one line.
        """
        Network.validate_config(networks)

    def reattach_domain_network(self,
                                domain: str,
                                network_name: str) -> str:
        """
        Reconnect a domain's interfaces after its network was recreated.

        Destroying a libvirt network deletes the bridge and libvirt does not
        put the guests back when it returns -- the domain keeps running with a
        tap that is attached to nothing. Two ways back:

        - hot: detach and re-attach the interface. Free when it works, but it
          needs pci hotplug support in the guest's machine type and an
          operating system that answers the unplug request. It fails outright
          with ``Bus 'pci.0' does not support hotplugging`` on machine types
          without it.
        - cold: power-cycle the domain. Always works, because the persistent
          domain XML still names the network, so the interface is rebuilt from
          scratch on boot.

        Hot is tried first and cold is the fallback.

        Args:
            domain: the domain name
            network_name: the fully qualified network name

        Returns:
            ``hot``, ``cold``, ``skipped`` (not running, or not attached) or
            ``failed``.
        """
        virsh = VirshCommand(provider_config=self.provider_config)

        iflist = virsh.execute("domiflist", domain, hide=True, warn=True)
        if not iflist.ok:
            return 'failed'

        interfaces = []
        for row in parse_domiflist(iflist.stdout):
            if row.type == 'network' and row.source == network_name:
                interfaces.append({'model': row.model, 'mac': row.mac})

        if not interfaces:
            return 'skipped'

        state = virsh.execute("domstate", domain, hide=True, warn=True)
        if not state.ok:
            return 'failed'
        state_text = state.stdout.strip()

        if 'shut off' in state_text:
            # a stopped domain rebuilds its interfaces from the persistent
            # config the next time it starts, so there is nothing to repair
            return 'skipped'

        if 'paused' in state_text or 'pmsuspended' in state_text:
            # the qemu process outlived the bridge, so the tap is dead just as
            # it is for a running guest -- resuming does not rebuild it. Wake
            # the guest so it can answer the shutdown request, then cycle it
            log.info(
                f"{domain}: is {state_text}, waking it so it can be "
                f"power-cycled back onto {network_name}")

            # a pmsuspended domain is asleep inside the guest OS; virsh resume
            # only lifts a libvirt-level pause and does nothing for it
            command = 'dompmwakeup' if 'pmsuspended' in state_text else 'resume'
            woken = virsh.execute(command, domain, hide=True, warn=True)
            if not woken.ok:
                log.warning(
                    f"{domain}: {command} failed ({woken.stderr.strip()}), "
                    f"the power cycle will have to force it off")

            return 'cold' if self._power_cycle(virsh, domain) else 'failed'

        if 'running' not in state_text:
            return 'skipped'

        if self._hot_replug(virsh, domain, network_name, interfaces):
            log.info(f"{domain}: re-attached to {network_name} without a reboot")
            return 'hot'

        log.info(
            f"{domain}: hot re-attach unavailable, power-cycling to restore "
            f"the link to {network_name}")
        return 'cold' if self._power_cycle(virsh, domain) else 'failed'

    @staticmethod
    def _interface_element(virsh, domain: str, mac: str) -> str | None:
        """
        Return the domain's own ``<interface>`` element for *mac*.

        Re-attaching a hand-built element would drop the pci address, mtu,
        driver options and boot order, so the nic would come back in a
        different slot and the guest's predictable interface name would change
        under it. Round-tripping libvirt's own element keeps the slot.
        """
        dumped = virsh.execute("dumpxml", domain, hide=True, warn=True)
        if not dumped.ok:
            return None
        try:
            root = ET.fromstring(dumped.stdout)
        except ET.ParseError:
            return None

        for interface in root.findall('./devices/interface'):
            element_mac = interface.find('mac')
            if element_mac is not None and \
                    (element_mac.get('address') or '').lower() == mac.lower():
                return ET.tostring(interface, encoding='unicode')
        return None

    @classmethod
    def _hot_replug(cls, virsh, domain: str, network_name: str,
                    interfaces: list[dict]) -> bool:
        """Detach and re-attach each interface. False if any step fails."""
        for interface in interfaces:
            element = cls._interface_element(virsh, domain, interface['mac'])
            if element is None:
                log.debug(
                    f"{domain}: could not read the interface element for "
                    f"{interface['mac']}")
                return False

            temp = tempfile.NamedTemporaryFile(
                mode='w', suffix='.xml', prefix='boxman-iface-', delete=False)
            try:
                temp.write(element)
                temp.close()

                detached = virsh.execute(
                    "detach-device", domain, temp.name, "--live",
                    hide=True, warn=True)
                if not detached.ok:
                    return False

                # detach-device returns once the unplug has been *requested*;
                # the guest still has to acknowledge it. Attaching the same mac
                # before it is gone is rejected as a duplicate, which would
                # send a guest that could have been fixed in place into a
                # needless reboot
                if not cls._wait_for_detach(virsh, domain, interface['mac']):
                    log.debug(
                        f"{domain}: interface {interface['mac']} did not go "
                        f"away after the detach request")
                    return False

                attached = virsh.execute(
                    "attach-device", domain, temp.name, "--live",
                    hide=True, warn=True)
                if not attached.ok:
                    # the interface is gone now, so only a power cycle can
                    # bring it back -- say so rather than reporting success
                    log.warning(
                        f"{domain}: interface {interface['mac']} was detached "
                        f"but could not be re-attached")
                    return False
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)

        return True

    @staticmethod
    def _wait_for_detach(virsh, domain: str, mac: str,
                         timeout: int = 10) -> bool:
        """Poll until *mac* is no longer listed on the running domain."""
        waited = 0
        while waited < timeout:
            iflist = virsh.execute("domiflist", domain, hide=True, warn=True)
            if not iflist.ok:
                return False
            if mac.lower() not in iflist.stdout.lower():
                return True
            time.sleep(1)
            waited += 1
        return False

    @staticmethod
    def _power_cycle(virsh, domain: str, timeout: int = 120) -> bool:
        """Shut the domain down gracefully (force after *timeout*) and start it."""
        virsh.execute("shutdown", domain, hide=True, warn=True)
        shutdown_and_wait(virsh, domain, timeout=timeout, logger=log)
        return virsh.execute("start", domain, hide=True, warn=True).ok

    def plan_network(self,
                     name: str = None,
                     info: dict[str, Any] | None = None,
                     bridges_to_come: Collection[str] = ()) -> dict[str, Any]:
        """
        Compare a configured network against its live libvirt definition.

        Args:
            name: the fully qualified network name
            info: the network block from the configuration
            bridges_to_come: host bridges that will be there and up by the
                time the plan is carried out, so are not asked for now (a
                dry run makes none)

        Returns:
            A plan dict as described in
            :func:`boxman.providers.libvirt.net_reconcile.diff_network`, with
            an extra ``create`` action when the network does not exist yet and
            an ``attached_vms`` list when it would have to be recreated.
        """
        # assign_new_bridge=False so that inspecting an existing network does
        # not consume a fresh virbrX for a network that already has one
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager)
        network.validate_definition()
        if network.bridge_name not in bridges_to_come:
            network.validate_runtime_prerequisites()

        empty = {'structural': [], 'host_ops': [], 'range_ops': [],
                 'attached_vms': [], 'actual': {}, 'inactive': False}

        defined = network.exists()
        if defined is None:
            # libvirt could not be asked at all (daemon down, socket
            # permissions, the runtime container stopped). That is emphatically
            # not "the network is missing", and creating it would be wrong
            log.error(
                f"network {name}: libvirt could not be queried, skipping it")
            return {'action': 'error', **empty}

        if not defined:
            return {'action': 'create', **empty}

        actual_xml = network.dump_xml()
        if actual_xml is None:
            log.error(
                f"network {name}: is defined but its XML could not be read, "
                f"skipping it")
            return {'action': 'error', **empty}

        actual = net_reconcile.parse_network_xml(actual_xml)
        desired = net_reconcile.desired_state(network)
        plan = net_reconcile.diff_network(desired, actual)

        ownership_conflict = net_reconcile.bridge_ownership_conflict(
            desired, actual,
            desired_bridge_is_pinned=network.pinned_bridge_name is not None)
        if ownership_conflict:
            raise ConfigError(f"network {name}: {ownership_conflict}")

        # When moving from an external bridge to an auto-named managed
        # nat/route/isolated network, reserve the replacement name while the
        # old network is still visible. Otherwise removal may make an external
        # ``virbr0`` look available and the new managed network will try to
        # claim it.
        if (plan['action'] == 'recreate'
                and actual.get('mode') == 'bridge'
                and desired.get('mode') in net_reconcile.MANAGED_BRIDGE_MODES
                and network.pinned_bridge_name is None):
            replacement = Network(
                name=name,
                info=info,
                provider_config=self.provider_config,
                assign_new_bridge=True,
                manager=self.manager)
            plan['replacement_bridge_name'] = replacement.bridge_name

        # the caller needs the state as it is on disk, not only the diff: a
        # recreate has to tear down the iptables rules belonging to the network
        # that is there now, which may be a different mode or subnet than the
        # one being defined in its place
        plan['actual'] = actual
        plan['attached_vms'] = (
            network.attached_domains() if plan['action'] == 'recreate' else [])

        # a defined network that is not running is drift too, and the content
        # diff cannot see it: a VM wired to it fails to start with "network is
        # not active". Happens after a manual `virsh net-destroy` or a host
        # reboot with autostart off
        plan['inactive'] = not network.is_active()
        if plan['inactive'] and plan['action'] == 'none':
            plan['action'] = 'live'

        return plan

    def start_network(self,
                      name: str = None,
                      info: dict[str, Any] | None = None) -> bool:
        """Start a defined-but-stopped network."""
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager)
        return network.start()

    def reconcile_network_isolation(self,
                                    name: str = None,
                                    info: dict[str, Any] | None = None,
                                    check_only: bool = False) -> str:
        """
        Re-assert the host isolation of a routed network.

        The rules are in-memory iptables state, so a host reboot or a manual
        flush drops them while libvirt autostarts the network again -- the
        network then comes back up unprotected and stays that way until
        something re-applies them. Nothing did, before this.

        Returns ``skipped``, ``ok``, ``drifted``, ``repaired`` or ``failed``.
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager)
        return network.reconcile_isolation(check_only=check_only)

    def apply_network_live_plan(self,
                                name: str = None,
                                info: dict[str, Any] | None = None,
                                plan: dict[str, Any] | None = None) -> bool:
        """
        Apply the live half of a plan to an existing network.

        Args:
            name: the fully qualified network name
            info: the network block from the configuration
            plan: the plan returned by :meth:`plan_network`

        Returns:
            True when every ``net-update`` succeeded.
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager)

        return network.apply_live_plan(plan or {})

    def network_attached_domains(self, name: str) -> list[str]:
        """
        The domains whose interfaces use the network *name*.

        Asked before removing a network the config no longer declares: the
        removal deletes the bridge, so a guest still attached to it is
        left with a dead nic.

        Args:
            name: the fully qualified network name.

        Returns:
            list: domain names, empty when nothing is attached.

        Raises:
            NetworkError: when the domains, or the interfaces of one of
                them, could not be listed -- which is not "none attached".
        """
        network = Network(
            name=name,
            info={},
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager,
        )
        return network.attached_domains(strict=True)

    def _listed_network_names(self, virsh: VirshCommand) -> list[str]:
        """
        Every network libvirt has defined, running or not.

        Raises:
            NetworkError: when libvirt could not be asked. That is not "no
                networks", and a removal deciding on it must stop.
        """
        result = virsh.execute("net-list", "--all", "--name",
                               hide=True, warn=True)
        if not result.ok:
            raise NetworkError(
                f"could not list the libvirt networks: "
                f"{(result.stderr or '').strip() or '(no stderr)'}")
        return [line.strip() for line in result.stdout.splitlines()
                if line.strip()]

    @staticmethod
    def _read_network_state(virsh: VirshCommand, name: str) -> dict[str, Any]:
        """
        A defined network's live XML, parsed.

        Raises:
            NetworkError: when the XML could not be read or parsed.
        """
        result = virsh.execute("net-dumpxml", name, hide=True, warn=True)
        if not result.ok or not (result.stdout or '').strip():
            raise NetworkError(
                f"network {name}: is defined but its XML could not be read: "
                f"{(result.stderr or '').strip() or '(no output)'}")
        try:
            return net_reconcile.parse_network_xml(result.stdout)
        except ET.ParseError as exc:
            raise NetworkError(
                f"network {name}: its XML could not be parsed: {exc}") from exc

    def live_network_state(self, name: str) -> dict[str, Any] | None:
        """
        The network *name* as libvirt has it defined, from its live XML.

        The cache records a network's address and bridge but not its mode,
        and the mode decides whether removing it also has to tear down
        iptables rules. Reading the definition avoids guessing -- and so
        does refusing to answer: a mode that cannot be read must not come
        back as "no mode", which ``Network`` would take for ``nat``.

        Args:
            name: the fully qualified network name.

        Returns:
            dict: the state :func:`net_reconcile.parse_network_xml` returns
            (``mode``, ``bridge_name``, ``ip_address``, ...), or None when a
            successful listing shows the network is not defined.

        Raises:
            NetworkError: when libvirt could not be asked, or the network is
                defined but its XML could not be read or parsed.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        if name not in self._listed_network_names(virsh):
            return None
        return self._read_network_state(virsh, name)

    def network_bridges(self) -> dict[str, str | None]:
        """
        The bridge of every network libvirt has defined.

        Asked before withdrawing the isolation rules of a network that is
        no longer defined: those rules are keyed on a bridge name, and one
        that another network now holds would have that network's rules
        withdrawn instead.

        Returns:
            dict: ``{network name: bridge name or None}``.

        Raises:
            NetworkError: when the listing, or any one definition, could not
                be read. A partial answer could miss exactly the holder.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        return {
            network: self._read_network_state(virsh, network).get('bridge_name')
            for network in self._listed_network_names(virsh)
        }

    def remove_network(self,
                       name: str = None,
                       info: dict[str, Any] | None = None) -> bool:
        """
        Complete removal of a network: destroy and undefine.

        Args:
            name: The name of the network

        Returns:
            True if successful, False otherwise
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            manager=self.manager
        )
        status = network.remove_network()
        return status

    def clone_vm(self,
                 new_vm_name: str,
                 src_vm_name: str,
                 info: dict[str, Any],
                 workdir: str) -> bool:
        """
        Clone a VM, create a bare PXE-boot VM, or create an ISO-boot VM,
        depending on boot_order[0]: 'network' → BareVM, 'cdrom' → IsoBootVM,
        anything else → CloneVM.

        Args:
            new_vm_name: Name of the new VM
            src_vm_name: Name of the source VM (unused when boot_order is network-first or cdrom-first)
            info: VM configuration information
            workdir: Working directory for disk images

        Returns:
            True if successful, False otherwise
        """
        boot_order = info.get('boot_order', ['hd'])
        if boot_order and boot_order[0] == 'network':
            from .bare_vm import BareVM
            bare = BareVM(
                vm_name=new_vm_name,
                info=info,
                provider_config=self.provider_config,
                workdir=workdir,
            )
            status = bare.create()
            if not status:
                raise RuntimeError(
                    f"Failed to create bare PXE VM '{new_vm_name}'"
                )
            return True

        if boot_order and boot_order[0] == 'cdrom':
            iso_path = info.get('_resolved_iso_path')
            if not iso_path:
                raise RuntimeError(
                    f"boot_order {boot_order} starts with 'cdrom' but "
                    f"'_resolved_iso_path' is not set in info for VM "
                    f"'{new_vm_name}'. Ensure the vm's cdroms: entry references a "
                    f"named iso from the isos: section."
                )
            iso_vm = IsoBootVM(
                vm_name=new_vm_name,
                info=info,
                provider_config=self.provider_config,
                workdir=workdir,
                iso_path=iso_path,
            )
            status = iso_vm.create()
            if not status:
                raise RuntimeError(
                    f"Failed to create ISO-boot VM '{new_vm_name}'"
                )
            return True

        cloner = CloneVM(
            src_vm_name=src_vm_name,
            new_vm_name=new_vm_name,
            info=info,
            provider_config=self.provider_config,
            workdir=workdir,
        )

        # -> bool: the ISO path above returns True, so the ordinary clone
        # must too, or the annotation lies about half the method.
        status = cloner.clone()
        if not status:
            raise RuntimeError(
                f"Failed to clone VM {src_vm_name} to {new_vm_name}"
            )
        return True

    def unit_names(self) -> list[str]:
        """
        The name of every domain this session's libvirt has, in any state,
        as ``virsh list --all --name`` lists them: the VMs of its clusters,
        and any other domain on the connection, which a caller tells apart
        by its name.

        Raises:
            ProvisionError: when libvirt cannot be asked. No domain is an
                empty list; a listing that failed is no answer.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            raise ProvisionError(
                f"could not list the domains via virsh (exit "
                f"{result.return_code}): "
                f"{(result.stderr or '').strip() or 'no error output'}")
        return [name.strip() for name in (result.stdout or '').splitlines()
                if name.strip()]

    def unit_states(self, names, managed_save: bool = False,
                    ) -> dict[str, tuple[str, str]]:
        """
        The virsh Id and the state of each domain of *names* that this
        session's libvirt has, as ``virsh list --all`` prints them: the Id
        a number, or '-' for one that is not running; the state 'running',
        'shut off', 'paused', ... A name it does not list is not in the
        answer.

        With *managed_save*, a domain libvirt calls shut off that also holds
        managed saved state reads ``'managedsave'``. The State column has no
        'saved' value to report, so without that every saved guest reads as
        an ordinary cold one, and ``up`` boots it from scratch, discarding
        the memory image ``down`` had just written (#164 FB-3). The second
        query is asked only when one of *names* is shut off: a running or
        paused domain cannot have a managed save waiting for it.

        Raises:
            ProvisionError: when libvirt cannot be asked, either time. An
                empty answer reads as "no such VM" or "nothing is saved",
                and acting on that after a failed query would provision over
                an unreachable project, or cold-boot a saved guest.
        """
        wanted = set(names)
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("list", "--all", hide=True, warn=True)
        if not result.ok:
            raise ProvisionError(
                f"could not query VM states via virsh (exit "
                f"{result.return_code}): "
                f"{(result.stderr or '').strip() or 'no error output'}")
        found: dict[str, tuple[str, str]] = {}
        for line in result.stdout.strip().splitlines():
            # the header (" Id   Name   State") and the line under it
            line = line.strip()
            if not line or line.startswith('---') or line.startswith('Id'):
                continue
            # " -    my-vm   shut off", " 3    my-vm   running"
            parts = line.split(None, 2)
            if len(parts) >= 3 and parts[1] in wanted:
                found[parts[1]] = (parts[0], parts[2].strip())
        if managed_save and any(state in _SHUT_OFF_STATES
                                for _id, state in found.values()):
            saved = self._managed_saves(virsh)
            for name, (dom_id, state) in found.items():
                if state in _SHUT_OFF_STATES and name in saved:
                    found[name] = (dom_id, 'managedsave')
        return found

    @staticmethod
    def _managed_saves(virsh: VirshCommand) -> set[str]:
        """
        The names of the domains that hold managed saved state, in one
        query, not one per domain.

        ``virsh list --all --managed-save`` would fold this into the first
        query of :meth:`unit_states`, but its display logic reports a
        domain whose save-presence probe *failed* as an ordinary shut-off
        one, which is exactly the fail-open answer this avoids (#164 FB-3).

        Raises:
            ProvisionError: when it cannot be asked. Treating that as
                "nothing is saved" would cold-boot guests whose memory image
                is on disk.
        """
        result = virsh.execute(
            "list", "--all", "--with-managed-save", "--name",
            hide=True, warn=True)
        if not result.ok:
            raise ProvisionError(
                f"could not determine which domains hold managed saved state "
                f"(exit {result.return_code}): "
                f"{(result.stderr or '').strip() or 'no error output'}\n"
                f"Refusing to continue: treating this as 'nothing is saved' "
                f"would cold-boot guests whose memory image is on disk.")
        return {
            line.strip() for line in result.stdout.splitlines() if line.strip()
        }

    def vm_exists(self, vm_name: str) -> bool:
        """Whether a domain named *vm_name* is registered with libvirt."""
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            return False
        names = [v.strip() for v in result.stdout.splitlines() if v.strip()]
        return vm_name in names

    def template_disks_present(self, vm_name: str) -> bool:
        """
        Whether every ``<disk device='disk'>`` source file referenced in
        *vm_name*'s domain XML exists on the host filesystem. Returns
        True if the domain is unknown (no claim about disks). CDROM
        sources are ignored — a missing seed.iso is normal.

        Detects the broken-template state where the libvirt domain is
        still registered after its backing qcow2 was deleted; virt-clone
        from such a "template" fails inscrutably ("cannot open directory
        ...: No such file or directory").
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("dumpxml", vm_name, hide=True, warn=True)
        if not result.ok:
            return True  # nothing to check
        try:
            root = ET.fromstring(result.stdout)
        except ET.ParseError:
            return True
        for disk in root.findall(".//disk"):
            if disk.get('device') != 'disk':
                continue
            source = disk.find("source")
            if source is None:
                continue
            path = source.get('file')
            if path and not os.path.isfile(path):
                self.logger.warning(
                    f"template '{vm_name}': disk file missing on host: {path}")
                return False
        return True

    def template_builder(self, entry: dict[str, Any], **template_kwargs):
        """
        The builder of the template *entry* declares, over this session's
        provider config (:func:`.templates.template_builder`). Its
        ``create_template(force=...)`` builds it.
        """
        from .templates import template_builder
        return template_builder(self, entry, **template_kwargs)

    def set_boot_order(self, vm_name: str, order: list[str]) -> bool:
        """
        Set the boot device order for a VM.

        Args:
            vm_name: Name of the VM
            order: List of boot devices in priority order, e.g. ['network', 'hd']

        Returns:
            True if successful
        """
        from lxml import etree

        editor = VirshEdit(self.provider_config)
        xml_content = editor.get_domain_xml(vm_name, inactive=True)

        tree = etree.fromstring(xml_content.encode('utf-8'))
        os_elem = tree.find('os')
        if os_elem is None:
            os_elem = etree.SubElement(tree, 'os')
        for b in os_elem.findall('boot'):
            os_elem.remove(b)
        for dev in order:
            boot = etree.SubElement(os_elem, 'boot')
            boot.set('dev', dev)

        modified_xml = etree.tostring(tree, encoding='unicode', pretty_print=True)
        self.logger.info(
            f"setting boot order for '{vm_name}' to {order}")
        return editor.redefine_domain(vm_name, modified_xml)

    def restore_boot_order(self, vm_name: str) -> bool:
        """Restore boot order to ['hd'] (local disk only)."""
        return self.set_boot_order(vm_name, ['hd'])

    def wait_for_ssh(self,
                     ip: str,
                     port: int = 22,
                     timeout: int = 600,
                     interval: int = 10) -> bool:
        """
        Poll for SSH availability on a host.

        Args:
            ip: IP address to connect to
            port: SSH port (default: 22)
            timeout: Maximum seconds to wait
            interval: Seconds between retries

        Returns:
            True if SSH becomes available before timeout
        """
        import socket
        import time

        elapsed = 0
        while elapsed < timeout:
            try:
                with socket.create_connection((ip, port), timeout=5):
                    self.logger.info(
                        f"SSH available on {ip}:{port} after {elapsed}s")
                    return True
            except OSError:
                self.logger.info(
                    f"SSH not yet available on {ip}, retrying in {interval}s...")
                time.sleep(interval)
                elapsed += interval
        self.logger.error(f"SSH timeout after {timeout}s on {ip}:{port}")
        return False

    def force_stop_vm(self, name: str) -> bool:
        """
        Force a domain to stop while keeping it defined (``virsh destroy``).

        Distinct from :meth:`destroy_vm`, which *undefines* the domain.
        This exists for recovering a crashed or dying guest: libvirt
        refuses ``start`` while a domain is still active, and a crashed
        domain is active.

        ``DestroyVM.force_shutdown_vm()`` cannot be used here — it gates
        on ``is_vm_running()``, which matches only the literal "running"
        state, so it would no-op on exactly the crashed domain this is
        meant to recover.

        Args:
            name: Name of the domain to force-stop

        Returns:
            True if the domain is shut off afterwards, False otherwise.
        """
        destroyer = DestroyVM(name=name, provider_config=self.provider_config)
        if destroyer.is_vm_shut_off():
            return True
        result = destroyer.virsh.execute("destroy", name, warn=True)
        if not result.ok:
            self.logger.error(
                f"could not force-stop {name}: "
                f"{(result.stderr or '').strip() or 'no stderr'}")
            return False
        return destroyer.is_vm_shut_off()

    def destroy_vm(self, name: str, force: bool = False) -> bool:
        """
        Destroy (remove) a vm: stop and undefine it. Its storage is left in
        place for the caller (see :meth:`DestroyVM.force_undefine_vm`).

        Args:
            name: Name of the vm to destroy
            force: Whether to forcefully destroy the vm

        Returns:
            True if successful, False otherwise
        """
        destroyer = DestroyVM(name=name, provider_config=self.provider_config)
        if not force:
            status = destroyer.remove()
        else:
            status = destroyer.force_undefine_vm()
        return status

    def confirm_vm_absent(self, name: str) -> bool:
        """
        Positively confirm that domain *name* no longer exists.

        Fails closed: only a successful libvirt query that proves the domain
        is absent returns True. Callers gate destructive disk cleanup on this
        rather than on :meth:`destroy_vm`'s return value, which reports
        success when the underlying query could not be answered at all.

        Args:
            name: Full name of the VM.

        Returns:
            True only when the domain is confirmed gone.
        """
        destroyer = DestroyVM(name=name, provider_config=self.provider_config)
        return destroyer.confirm_absent()

    def teardown_vm(self, full_vm_name: str,
                    disk_dirs: list[str] | None,
                    legacy_disks: list[str] | None, *,
                    cluster_workdirs, cluster_disk_snapshot_dirs,
                    cluster_memory_snapshot_dirs, split_workdirs,
                    collect_workdirs) -> None:
        """
        Undefine *full_vm_name* and remove the storage it owns
        (:class:`.vm_teardown.VMTeardown`). The directories of its project's
        config are the calls that read them, each made where the teardown
        needs it: every cluster's workdir (*cluster_workdirs*), each one's
        ``disk_snapshot_dir`` and ``memory_snapshot_dir`` (raising
        ``ConfigError`` for one that is not usable), the workdirs as a
        boxman before #294 spelled them (*split_workdirs*), and every
        workdir of the config (*collect_workdirs*), where a VM whose domain
        names no disk is looked for.
        """
        from .vm_teardown import VMTeardown
        VMTeardown(self.logger, cluster_workdirs, cluster_disk_snapshot_dirs,
                   cluster_memory_snapshot_dirs, split_workdirs,
                   collect_workdirs)._teardown_vm(
            self, full_vm_name, disk_dirs, legacy_disks)

    def vm_disk_records(self, full_vm_name: str) -> list[DiskRecord] | None:
        """
        Return boxman's disk ownership records for *full_vm_name* (see
        ``disk_ownership``), or ``None`` when the domain carries none. Must
        run before the domain is undefined.

        Args:
            full_vm_name: Full name of the VM.

        Raises:
            ProvisionError: If the records are present but cannot be read.
                That is never grounds for removing a disk, and must not be
                mistaken for "no records", which lets a deprovision fall
                back to removing declared disks by name.
        """
        virsh = VirshCommand(
            provider_config=self.provider_config)
        return read_disk_records(virsh, full_vm_name)

    @read_cache.fresh
    def disk_paths_in_use(self, media: dict[str, str] | None = None
                          ) -> FilesInUse | None:
        """
        Map every image file a defined domain uses to that domain's name.

        With *media*, each CD-ROM or floppy source of a domain, as either
        inventory names it, is mapped to that domain there too, as read in
        the same pass (``snapshot prune`` scans no directory one is in).

        Covers each domain's disk and CD-ROM sources in both its live and
        its persistent definition, and every layer of their backing chains,
        by path — resolved where that can be done strictly, else as named —
        and by identity, which is what decides: a caller tells whether a
        file it is about
        to delete is still some domain's disk or the base of one. Plain
        ``domblklist`` of a running domain reports only the live
        definition, while the persistent one — what the domain uses on its
        next start — can name a different disk, or an overlay backed by one.
        For a transient domain ``--inactive`` reports its one definition
        (libvirt 10.0), so the same two queries cover it.

        Fails closed: ``None`` when the domain list (``virsh list --all
        --uuid --name``: each domain's name and UUID), either inventory of
        any domain, or any backing chain cannot be read, or reads as
        incomplete — a partial answer would let a caller delete a file that
        is still in use. An explicitly empty slot (``-``) is not a source,
        and neither is a ``network`` row: it names no file on this host. A
        ``volume`` row is read at the local path its volume resolves to
        (:meth:`vm_storage_devices`). A source confirmed absent (see
        :meth:`_source_absent`) — a deleted seed ISO still attached — uses
        nothing in a domain positively shut off; in one that runs, QEMU can
        hold the unlinked image open together with the images below it,
        whose files may still exist, so exactly the chain libvirt records
        for it in the live definition is taken as held (:meth:`_held_below`)
        — and when that cannot be told, the scan fails.

        A block job — a block copy, say — can write into a destination no
        inventory lists, and the domain running it holds that file and
        every image below it until the job ends. Only an active domain runs
        one, so the live definition of each domain ``virsh list`` reports
        active is read for them, once, shared with :meth:`_held_below`
        (:meth:`_block_job_files`); when that list, a live definition or a
        destination's chain cannot be read, the scan fails.

        A domain can go away while the scan runs: ``deprovision`` tears
        VMs down in parallel, and a sibling's teardown undefines it after
        the listing. Once what a domain uses cannot be told — its
        inventory, its state or its live definition cannot be read, or the
        chain of a source, or what that definition names, cannot be
        followed — and a fresh, successful listing taken since names
        neither it nor its UUID, it holds nothing and is skipped, with
        whatever was read of it (:meth:`_raise_if_gone`). One still listed
        — a running domain undefined meanwhile stays listed, transient,
        until it stops — or a listing that fails still fails the scan, and
        so does one renamed meanwhile (``virsh domrename``: its UUID listed
        under another name), which keeps its disks under a name the scan
        never read.

        Every file is recorded by its identity too, ``(st_dev, st_ino)``
        read host-side (:attr:`FilesInUse.identities`), so a teardown
        recognises it under a name no resolved path unifies with its own —
        a bind mount, a hard link, a path only root resolves. Each is read
        from the name it was given — by the domain, ``qemu-img`` or libvirt
        — never from a resolved one (:meth:`_identify`). A file the boxman
        process may not look up — another user's domain keeping its disks in
        that user's home — is read through ``sudo`` where this provider runs
        ``stat`` under sudo. A file whose identity cannot be read, other
        than for naming no file, fails the scan: it could be any file.

        Chains are read as :meth:`_read_backing_chain` reads them, so the
        0600 pool volumes libvirt makes every clone disk — which the user's
        ``qemu-img`` cannot open under ``use_sudo: false`` — are read
        through libvirt (#221), each after a refresh of the pools it reads:
        a refresh made for one domain's chain is never trusted for
        another's, whose image may have been rebased meanwhile (#221 review
        R1).

        The domains are read side by side, :data:`.scan_pool.WORKERS_KEY`
        at a time (:class:`.scan_pool.InOrder`), each exactly as before;
        what each one uses is then taken in the order they were listed. A
        file two domains use is credited to the one listed first, and the
        first domain whose read decides -- it failed, or it was renamed --
        decides the scan, as when they were read one after another.

        A scan that fails says why once, as a warning, whichever thread
        read what failed it: what could not be read, of which domain, why
        (the failing command's error), and how to get past it. It is left
        for the callers that keep files because of it to name, too
        (:func:`.disk_cleanup.last_scan_failure`). A command that scans
        again, in the same process or in one it forked (a teardown scans
        once per VM, in a worker each, and again for the workspace), warns
        of the same failure once (:meth:`_name_blocker`); the callers still
        name it with the files they keep.
        """
        record_scan_failure(None)
        try:
            return self._scan_in_use(media)
        except _ScanFailedError as failed:
            self._name_blocker(failed.failure.warning())
            record_scan_failure(failed.failure)
            return None

    def _name_blocker(self, message: str) -> None:
        """
        Warn *message*, why an in-use scan failed, once per command
        (:class:`_NamedOnce`); its repeats go to the debug log.
        """
        if _NAMED.first(message):
            self.logger.warning(message)
        else:
            self.logger.debug(message)

    def _scan_in_use(self, media: dict[str, str] | None) -> FilesInUse:
        """
        :meth:`disk_paths_in_use`'s scan.

        Raises:
            _ScanFailedError: What other domains use cannot be told.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        listing = virsh.execute("list", "--all", "--uuid", "--name",
                                warn=True)
        if not listing.ok:
            raise _ScanFailedError(ScanFailure(
                f"could not read the domain list (virsh list: "
                f"{_command_error(listing)})",
                "retry once libvirt answers"))
        domains = _listed_domains(listing.stdout)
        if domains is None:
            raise _ScanFailedError(ScanFailure(
                "could not read the domain list: virsh list --all --uuid "
                "--name printed a line that is not a UUID and a name",
                "retry"))
        running = virsh.execute("list", "--name", warn=True)
        if not running.ok:
            raise _ScanFailedError(ScanFailure(
                f"could not list the running domains "
                f"({_command_error(running)}), so which files their block "
                f"jobs hold cannot be told",
                "retry once libvirt answers"))
        active = {line.strip() for line in running.stdout.splitlines()}
        reads = _ChainReads(self.provider_config)
        # each domain's media into a map of its own, merged into *media* in
        # listing order like its files, so the first listed keeps a source
        seen: list[dict[str, str] | None] = [
            None if media is None else {} for _ in domains]

        def read(index: int) -> FilesInUse:
            domain, uuid = domains[index]
            return self._files_used_by(virsh, reads, domain, uuid,
                                       domain in active, media=seen[index])

        in_use = FilesInUse()
        # a read that failed raises its _ScanFailedError here, in listing
        # order, so the first that decides is the one the scan names
        with InOrder(read, range(len(domains)),
                      self._scan_workers()) as outcomes:
            for (domain, _uuid), its_media, outcome in zip(
                    domains, seen, outcomes, strict=True):
                try:
                    used = outcome.result()
                except _DomainGoneError:
                    used = _GONE
                except _DomainRenamedError as renamed:
                    used = renamed
                # recorded before what it uses was read, gone or not
                for source, owner in (its_media or {}).items():
                    media.setdefault(source, owner)
                if used is _GONE:
                    self.logger.debug(
                        f"domain {domain} went away during the in-use scan, "
                        f"so it holds nothing")
                    continue
                if isinstance(used, _DomainRenamedError):
                    raise _ScanFailedError(ScanFailure(
                        f"domain {domain} was renamed {used.name} while the "
                        f"in-use scan read it, so what it uses was not read",
                        "retry"))
                _merge_in_use(in_use, used)
        return in_use

    def _scan_workers(self) -> int:
        """How many domains a host-wide scan reads at once
        (:func:`.scan_pool.scan_workers`)."""
        return scan_workers(self.provider_config, self.logger)

    def files_in_use(self, paths: list[str],
                     scan=None) -> dict[str, str] | None:
        """
        Which of *paths* have to stay because a domain uses them, from one
        host-wide in-use scan (:meth:`disk_paths_in_use`) however many
        paths there are. Several VMs' files can be asked about together,
        the CD-ROM overlays their reverts made say, at one scan's cost
        rather than one scan each.

        Returns:
            ``{path: why it has to stay}`` for each one that does: a domain
            uses it, by the name given, its resolved path, or its identity
            (``st_dev``, ``st_ino``, links followed); or its identity
            cannot be read other than for naming no file. A path left out
            is one no domain uses, or one that is not there. ``None`` when
            the scan fails: every path has to stay.

        The answer is the scan's, as of when it ran. Ask once the command
        has done whatever changes what the domains use (its reverts, its
        media changes): a scan taken before them knows nothing of them.
        *scan*, when given, is asked instead of :meth:`disk_paths_in_use`:
        a teardown's, taken once the domain is gone and shared with its
        storage removal (:meth:`FilesInUse.reasons`).
        """
        in_use = (scan or self.disk_paths_in_use)()
        if in_use is None:
            return None
        return in_use.reasons(paths)

    def _files_used_by(self, virsh, reads: _ChainReads, domain: str,
                       uuid: str, active: bool,
                       media: dict[str, str] | None = None
                       ) -> FilesInUse:
        """
        What *domain*, whose UUID is *uuid*, uses, as
        :meth:`disk_paths_in_use` maps it — every chain read through the
        scan's *reads* — and its block jobs too when it is *active*. Its
        CD-ROM and floppy sources go into *media* as well, when given.

        Returns:
            The map.

        Raises:
            _DomainGoneError, _DomainRenamedError: What it uses could not be
                told, and *domain* went away or was renamed since
                (:meth:`_raise_if_gone`).
            _ScanFailedError: What it uses cannot be told, and why.
        """
        rows, why = self._storage_devices(domain)
        if rows is None:
            self._raise_if_gone(virsh, domain, uuid)
            raise _ScanFailedError(ScanFailure(
                f"could not list the disks of domain {domain} ({why})",
                f"fix or undefine domain {domain}"))
        sources = {row.source for row in rows
                   if row.type not in REMOTE_SOURCE_TYPES
                   and row.source != '-'}
        volumes = {row.source for row in rows if row.type == 'volume'}
        if media is not None:
            for row in rows:
                if row.device in ('cdrom', 'floppy') and row.source in sources:
                    media.setdefault(row.source, domain)
        live: dict[str, ET.Element | None] = {}
        used = FilesInUse()
        # the chains side by side too, a domain with many disks being as
        # slow as many domains, and taken in the order they were read before
        ordered = sorted(sources)
        with InOrder(lambda source: self._backing_chain_files(reads, source),
                     ordered, self._scan_workers()) as chains:
            for source, outcome in zip(ordered, chains, strict=True):
                chain, why = outcome.result()
                if chain is None:
                    found, note = self._probe_source(source, sudo=reads.sudo)
                    if found != _ABSENT:
                        # not proved absent — which a source spelled
                        # otherwise than normalised never is — so possibly
                        # there
                        self._raise_if_gone(virsh, domain, uuid)
                        raise _ScanFailedError(self._unread_chain(
                            reads, domain, source, why, found, note))
                    held = self._held_below(virsh, domain, uuid, source,
                                            source in volumes, live)
                    for path in held:
                        try:
                            found = self._identify(path)
                        except OSError as exc:
                            raise _ScanFailedError(ScanFailure(
                                f"could not read the identity of {path}, "
                                f"which domain {domain} holds ({exc})",
                                "make it accessible")) from exc
                        if found is None:
                            continue      # deleted too: nothing to protect
                        name, identity = found
                        used.setdefault(name, domain)
                        used.identities.setdefault(identity, domain)
                    continue
                self._record_in_use(used, domain, chain)
        if active:
            jobs = self._block_job_files(virsh, reads, domain, uuid, live)
            self._record_in_use(used, domain, jobs)
        return used

    @staticmethod
    def _unread_chain(reads: _ChainReads, domain: str, source: str, why: str,
                      found: str, note: str) -> ScanFailure:
        """
        Why the in-use scan fails at *source*, a disk of *domain* whose
        backing chain could not be read (*why*, as the read told it), and
        which the probe found (*found*, :meth:`_probe_source`) there, or could
        not tell (*note*, why its run through sudo failed, if it did); and the
        ways past it. A file that may not be there is not asked to be made
        readable, and ``use_sudo`` is offered only where ``qemu-img`` runs
        without it.
        """
        problem = (f"could not read the backing chain of {source}, a disk of "
                   f"domain {domain} ({why})")
        if found == _PRESENT:
            ways = [f"make {source} readable",
                    f"fix or undefine domain {domain}"]
        else:
            problem += (", and whether that file is there cannot be told"
                        + (f" ({note})" if note else ""))
            ways = [f"fix or undefine domain {domain}",
                    f"make the directories on the way to {source} readable"]
        if not reads.sudo:
            ways.append("set use_sudo: true")
        return ScanFailure(problem,
                           ", ".join(ways[:-1]) + ", or " + ways[-1])

    def _raise_if_gone(self, virsh, domain: str, uuid: str) -> None:
        """
        Raise :class:`_DomainGoneError` when a fresh, successful ``virsh list
        --all --uuid --name`` names neither *domain* nor its *uuid*, and
        :class:`_DomainRenamedError` when it names that UUID under another
        name.

        Asked once something about *domain* could not be read, so the
        listing is newer than that failure: a domain it does not name, by
        name or UUID, has neither a definition nor a process — one
        undefined while it runs becomes transient and stays listed until
        it stops — and holds nothing. Renamed (``virsh domrename``), it is
        the same domain with the same disks under a name the scan never
        read. One still named — or a new domain defined under that name —
        or a listing that fails or cannot be read, proves nothing, and the
        caller fails closed. Every failure lists anew, never reusing an
        answer: an earlier listing could miss a domain defined again under
        the same name since, which must count as there. That a domain is
        gone is never read from an error's text.
        """
        listing = virsh.execute("list", "--all", "--uuid", "--name",
                                warn=True)
        if not listing.ok:
            return
        listed = _listed_domains(listing.stdout)
        if listed is None or domain in {name for name, _ in listed}:
            return
        renamed = [name for name, uid in listed if uid == uuid]
        if renamed:
            raise _DomainRenamedError(renamed[0])
        raise _DomainGoneError(domain)

    def _record_in_use(self, in_use: FilesInUse, domain: str,
                       paths: list[str]) -> None:
        """
        Record *paths*, each as it was named, as used by *domain*: by the
        name :meth:`_identify` gives it, and by its identity when it names a
        file — a file that is not there by its resolved path alone.

        Raises:
            _ScanFailedError: An identity cannot be read other than for
                naming no file — it could be any file.
        """
        for path in paths:
            try:
                found = self._identify(path)
            except OSError as exc:
                raise _ScanFailedError(ScanFailure(
                    f"could not read the identity of {path}, which domain "
                    f"{domain} uses ({exc})",
                    "make it accessible")) from exc
            if found is None:
                in_use.setdefault(os.path.realpath(path), domain)
                continue
            name, identity = found
            in_use.setdefault(name, domain)
            in_use.identities.setdefault(identity, domain)

    def _identify(self, path: str) -> tuple[str, tuple[int, int]] | None:
        """
        *path*, as it was named, the way the in-use scan records a file:
        the name to protect it by, and its identity ``(st_dev, st_ino)``,
        symlinks followed, read host-side — or ``None`` when it names no
        file.

        Read as the boxman process first. Then the name is the resolved
        path when ``os.path.realpath(strict=True)`` can make every lookup on
        the way, else the name as given: a successful ``stat`` does not make
        resolution exact (a relative name read through the current
        directory, a ``/proc/<pid>/fd`` link), and the identity, read from
        the name itself, is what protects the file. Refused that
        (``EACCES``: a directory on the way it may not
        search — another user's home, where a domain of theirs keeps its
        disks), the identity is read with ``sudo -n stat -L`` from the name
        as given, and that name, unresolved, is the one recorded. Never from
        a resolved path: ``os.path.realpath``, unable to look inside such a
        directory, takes a symlink there for a directory and folds a
        following ``..`` by its spelling alone, which can name another file
        that exists — and the identity of that one, not of the file the
        domain uses, would be recorded.

        Sudo stands in only when this provider runs ``stat`` under sudo
        (:meth:`LibVirtCommandBase.sudo_prefix`: ``use_sudo``, or ``stat``
        in ``force_sudo_commands``), and only under the local runtime: under
        docker-compose a shell command runs in the runtime container, whose
        mounts are not this host's, and an identity read there is not one to
        compare with the host's. ``-n``: sudo never prompts for a password,
        it fails.

        Raises:
            OSError: The identity cannot be read, other than for naming no
                file, and no sudo read stands in for it — sudo is not this
                provider's for ``stat``, or the read through it failed or
                answered something other than two numbers. A missing file
                is never told from an unreadable one by ``stat``'s error
                text: where the read through sudo fails, *path* names no
                file only once the absence probe, run through sudo as well,
                answers that it is absent (:meth:`_identity_through_sudo`)
                — a file a snapshot of another user's domain names, deleted
                from that user's 0700 home.
        """
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        except PermissionError as refused:
            identity = self._identity_through_sudo(path, refused)
            return None if identity is None else (path, identity)
        try:
            name = os.path.realpath(path, strict=True)
        except OSError:
            name = path         # best effort only: the identity decides
        return name, (st.st_dev, st.st_ino)

    def _identity_through_sudo(self, path: str, refused: PermissionError
                               ) -> tuple[int, int] | None:
        """
        :meth:`_identify` for *path*, as it was named, which the boxman
        process was *refused*: ``sudo -n stat -L``, on this host; ``None``
        when that read fails and the absence probe, asked through ``sudo``
        too (:meth:`_probe_source`), answers that *path* is absent.

        Only that probe's positive answer counts: its name is not listed in
        the nearest directory on its way root may read, or looking it up
        there fails with ENOENT. A lookup root is refused (a user's FUSE
        mount without ``allow_root``) tells nothing, and the identity then
        still cannot be read.

        Raises:
            OSError: *refused* itself when sudo may not stand in, or one
                saying why the read through sudo gave no identity.
        """
        stat_cmd = f"stat -L --printf='%d %i' -- {shlex.quote(path)}"
        cmd = LibVirtCommandBase(provider_config=self.provider_config)
        if (self.provider_config.get('runtime', 'local') != 'local'
                or not cmd.sudo_prefix(stat_cmd)):
            raise refused
        result = cmd.execute_shell(f"sudo -n {stat_cmd}", warn=True)
        answer = (result.stdout or "").strip() if result.ok else ""
        identity = re.fullmatch(r"(\d+) (\d+)", answer)
        if identity is None:
            if (not result.ok
                    and self._probe_source(path, sudo=True)[0] == _ABSENT):
                return None
            why = (f"it answered {answer!r}" if result.ok
                   else (result.stderr or "").strip() or "it failed")
            raise OSError(
                f"{refused}; and through sudo -n stat: {why}") from refused
        return (int(identity.group(1)), int(identity.group(2)))

    def _block_job_files(self, virsh, reads: _ChainReads, domain: str,
                         uuid: str,
                         live: dict[str, ET.Element | None]) -> list[str]:
        """
        The files the block jobs of *domain*, an active domain whose UUID
        is *uuid*, hold.

        A block job can write into a destination no inventory lists (a
        block copy's target): the ``<mirror>`` of its disk in the live
        definition names it, by its ``file`` attribute or its ``<source>``
        (``file`` or ``dev``). Each destination is read like a source of
        *domain*, with every image below it (:meth:`_backing_chain_files`).
        A ``network`` one names nothing on this host.

        Returns:
            Their names as given.

        Raises:
            _DomainGoneError, _DomainRenamedError: They cannot be told, and
                *domain* went away or was renamed (:meth:`_raise_if_gone`).
            _ScanFailedError: They cannot be told, and why: the live
                definition cannot be read, a mirror names no file, or a
                destination's chain cannot be read.
        """
        definition = self._live_definition(virsh, domain, live)
        if definition is None:
            self._raise_if_gone(virsh, domain, uuid)
            raise _ScanFailedError(ScanFailure(
                f"could not read the live definition of domain {domain}, "
                f"which names the files a block job on it holds",
                "retry"))
        held: list[str] = []
        for disk in definition.findall("./devices/disk"):
            mirror = disk.find("mirror")
            if mirror is None or mirror.get("type") in REMOTE_SOURCE_TYPES:
                continue
            target = disk.find("target")
            dev = "?" if target is None else target.get("dev", "?")
            own = mirror.find("source")
            destination = mirror.get("file") or (
                None if own is None else own.get("file") or own.get("dev"))
            if not destination:
                self._raise_if_gone(virsh, domain, uuid)
                raise _ScanFailedError(ScanFailure(
                    f"a block job on domain {domain} (disk {dev}) holds a "
                    f"destination its live definition names no file for",
                    f"retry once the job has ended (virsh blockjob {domain} "
                    f"{dev})"))
            chain, why = self._backing_chain_files(reads, destination)
            if chain is None:
                self._raise_if_gone(virsh, domain, uuid)
                raise _ScanFailedError(ScanFailure(
                    f"a block job on domain {domain} holds {destination} "
                    f"(disk {dev}), whose backing chain could not be read "
                    f"({why})",
                    f"make {destination} readable, or retry once the job has "
                    f"ended (virsh blockjob {domain} {dev})"))
            held.extend(path for path in chain if path not in held)
        return held

    @staticmethod
    def _live_definition(virsh, domain: str,
                         live: dict[str, ET.Element | None]) -> ET.Element | None:
        """*domain*'s live definition (``virsh dumpxml``), read once per
        domain into *live*; ``None`` when it cannot be read or parsed."""
        if domain not in live:
            dumped = virsh.execute("dumpxml", domain, warn=True)
            try:
                live[domain] = (ET.fromstring(dumped.stdout)
                                if dumped.ok else None)
            except ET.ParseError:
                live[domain] = None
        return live[domain]

    def vm_storage_devices(self, vm_name: str) -> list[DomblkRow] | None:
        """
        Every block device of *vm_name* in its live and its persistent
        definition, as ``domblklist --details`` rows (type, device, target,
        source), de-duplicated.

        Plain ``domblklist`` of a running domain reports only the live
        definition; the persistent one — what it uses on its next start —
        can name other media or disks. For a transient domain
        ``--inactive`` reports its one definition (libvirt 10.0).

        A ``volume`` row names a storage-pool volume, not a path, yet a
        volume of a directory pool is a local file; its Source is resolved
        to that path (see :meth:`_resolve_volume_rows`). A ``network`` row
        (RBD, iSCSI, NBD, ...) is kept as reported: it names no local file.

        Returns:
            The rows, or ``None`` when either inventory cannot be read,
            reads as incomplete (see :func:`parse_domblklist_strict`), holds
            a volume that cannot be resolved, or a source type that is
            neither a local path nor remote — anything unknown fails closed.
        """
        return self._storage_devices(vm_name)[0]

    def _storage_devices(self, vm_name: str
                         ) -> tuple[list[DomblkRow] | None, str]:
        """:meth:`vm_storage_devices`, as ``(rows, "")``, or ``(None,
        why)`` when it answers ``None``."""
        virsh = VirshCommand(provider_config=self.provider_config)
        rows: list[DomblkRow] = []
        for inactive in ((), ("--inactive",)):
            command = " ".join(("virsh domblklist", *inactive))
            blklist = virsh.execute(
                "domblklist", vm_name, "--details", *inactive, warn=True)
            if not blklist.ok:
                return None, f"{command}: {_command_error(blklist)}"
            parsed = parse_domblklist_strict(blklist.stdout)
            if parsed is None:
                return None, f"{command} printed a table it cannot read"
            filled = [row for row in parsed if row.source != '-']
            unknown = sorted({row.type for row in filled}
                             - LOCAL_SOURCE_TYPES - REMOTE_SOURCE_TYPES)
            if unknown:
                return None, (f"{command} lists a disk of type "
                              f"{', '.join(unknown)}, which boxman cannot "
                              f"follow")
            if any(row.type == 'volume' for row in filled):
                parsed = self._resolve_volume_rows(
                    virsh, vm_name, inactive, parsed)
                if parsed is None:
                    return None, (f"{command} lists a volume whose file "
                                  f"could not be told")
            rows.extend(row for row in parsed if row not in rows)
        return rows, ""

    @staticmethod
    def _resolve_volume_rows(virsh, vm_name: str, inactive: tuple,
                             rows: list[DomblkRow]) -> list[DomblkRow] | None:
        """
        *rows* with each ``volume`` row's Source replaced by the volume's
        local path: its pool and volume come from the same definition's XML
        (``domblklist`` shows only the volume), its path from ``virsh
        vol-path``. ``None`` when any of it cannot be read.
        """
        dumped = virsh.execute("dumpxml", vm_name, *inactive, warn=True)
        if not dumped.ok:
            return None
        try:
            root = ET.fromstring(dumped.stdout)
        except ET.ParseError:
            return None
        volumes = {}
        for disk in root.findall("./devices/disk[@type='volume']"):
            target = disk.find("target")
            source = disk.find("source")
            if target is None or source is None:
                continue
            volumes[target.get("dev")] = (source.get("pool"),
                                          source.get("volume"))
        resolved = []
        for row in rows:
            if row.type == 'volume' and row.source != '-':
                pool, volume = volumes.get(row.target, (None, None))
                if not pool or not volume:
                    return None
                path = virsh.execute("vol-path", volume, pool=pool, warn=True)
                if not path.ok or not (path.stdout or '').strip():
                    return None
                row = row._replace(source=path.stdout.strip())
            resolved.append(row)
        return resolved

    def refresh_pools_holding(self, paths: list[str]) -> list[str]:
        """Refresh the active pools whose directory held one of *paths*
        (see :func:`storage_pools.refresh_pools_holding`)."""
        return refresh_pools_holding(
            VirshCommand(provider_config=self.provider_config), paths)

    def backing_chains(self,
                       sources: list[str]) -> dict[str, list[str]] | None:
        """
        The backing chain of each of *sources*, the source first and the
        image at the bottom of the chain last — each layer as ``qemu-img``
        named it, not resolved: a layer that is a symlink must stay
        recognisable as one (callers compare resolved paths themselves).

        A source confirmed absent (see :meth:`_source_absent`) has no chain
        and nothing below it to protect — a seed ISO still attached after
        it was deleted, which boxman tolerates elsewhere — and is left out.
        Any other source whose chain cannot be read makes the whole answer
        ``None``: an existing image that cannot be read may depend on
        anything. One the user may not read is read through libvirt
        (:meth:`_read_backing_chain`), after a refresh of each pool that
        chain reads.

        Returns:
            ``{source: chain}`` for every source that is there, or ``None``
            when the chain of one that is not confirmed absent cannot be
            read.
        """
        reads = _ChainReads(self.provider_config)
        chains: dict[str, list[str]] = {}
        for source in sources:
            images, _why = self._read_backing_chain(reads, source)
            if images is None:
                if self._source_absent(source, sudo=reads.sudo):
                    continue
                return None
            chain: list[str] = []
            seen: set[str] = set()
            for image in images:
                resolved = os.path.realpath(image['filename'])
                if resolved not in seen:
                    seen.add(resolved)
                    chain.append(image['filename'])
            chains[source] = chain
        return chains

    def _held_below(self, virsh, domain: str, uuid: str, missing: str,
                    volume: bool,
                    live: dict[str, ET.Element | None]) -> list[str]:
        """
        The files *domain*, whose UUID is *uuid*, holds open below
        *missing*, one of its sources confirmed absent.

        None, if it is positively shut off. Otherwise QEMU can hold the
        unlinked image open together with the images below it: exactly the
        backing chains libvirt records in the domain's live definition for
        every disk with that source (:func:`_backing_store_files`; ``virsh
        dumpxml``, read once per domain into *live*), all of them — or
        nothing when no live disk has that source, only the persistent
        definition, which QEMU does not hold. The state is asked only once the absence is
        confirmed, which makes it safe to act on: a domain that starts
        after this cannot open a path that no longer exists, and one that
        stopped before has released its files.

        Returns:
            The held files' paths — some may be gone as well.

        Raises:
            _DomainGoneError, _DomainRenamedError: They cannot be told, and
                *domain* went away or was renamed (:meth:`_raise_if_gone`).
            _ScanFailedError: They cannot be told, and why: the state or the
                live definition cannot be read, *missing* is a pool volume
                (*volume*), or its recorded chain cannot be followed.
        """
        result = virsh.execute("domstate", domain, warn=True)
        state = (result.stdout or "").strip() if result.ok else ""
        if state == "shut off":
            return []
        if not state:
            why = "its state could not be read"
        elif volume:
            why = "it is a storage-pool volume, whose chain is not followed"
        else:
            definition = self._live_definition(virsh, domain, live)
            if definition is None:
                why = "its live definition could not be read"
            else:
                held: list[str] = []
                for disk in _live_disks(definition, missing):
                    files, why = _backing_store_files(disk)
                    if files is None:
                        break
                    held.extend(f for f in files if f not in held)
                else:
                    return held
        self._raise_if_gone(virsh, domain, uuid)
        raise _ScanFailedError(ScanFailure(
            f"domain {domain} is {state or 'in an unknown state'} with "
            f"{missing} attached, which no longer exists, and {why}, while "
            f"QEMU can hold that file open with the images below it",
            f"detach {missing} from {domain}, or shut that VM down"))

    def _source_absent(self, path: str, sudo: bool = False) -> bool:
        """Whether *path* positively does not exist where ``qemu-img``
        reads it (:meth:`_probe_source`)."""
        return self._probe_source(path, sudo=sudo)[0] == _ABSENT

    def _probe_source(self, path: str, sudo: bool = False) -> tuple[str, str]:
        """
        Whether *path* exists where ``qemu-img`` reads it: ``(answer,
        note)``, the answer :data:`_ABSENT`, :data:`_PRESENT`, or ``""``
        when it cannot be told, and a note saying why the probe through
        ``sudo`` could not run, when it could not.

        Asked through the same command wrapper ``qemu-img`` runs through,
        so under the docker-compose runtime it is answered inside the
        runtime container, whose mounts are not this host's — and never
        inferred from ``qemu-img``'s error text. Only a path with no
        directory entry at all is absent (:func:`_absence_probe`): its name
        is not in the listing of the nearest directory on its way the probe
        can look up and search, or, where it may not read that directory,
        looking the name up fails with ENOENT. Only an absolute, normalised
        path is probed, so the directories checked are the ones it resolves
        through.

        Asked as the user first, as before. Only when that cannot tell, and
        *sudo* — ``qemu-img`` ran under it (:attr:`_ChainReads.sudo`) — it is
        asked again through ``sudo -n``: a file deleted from a directory only
        root may read (another user's 0700 home) is then told absent. Root
        lists what the user lists; it may be refused what the user is not
        (a FUSE mount), which the listing tells apart from a missing file.
        ``-n``: sudo never prompts for a password; it fails, and a probe
        that does not run proves nothing.
        """
        if not os.path.isabs(path) or os.path.normpath(path) != path:
            return "", ""
        probe = LibVirtCommandBase(override_config_use_sudo=False,
                                   provider_config=self.provider_config)
        command = _absence_probe(path)
        answer = _probe_answer(probe.execute_shell(command, warn=True))
        if answer or not sudo:
            return answer, ""
        result = probe.execute_shell(f"sudo -n sh -c {shlex.quote(command)}",
                                     warn=True)
        if not result.ok:
            return "", (f"sudo -n would not run the probe: "
                        f"{_command_error(result)}")
        return _probe_answer(result), ""

    def path_absent(self, path: str) -> bool:
        """
        Whether *path* positively does not exist where this session's
        libvirt sees it (:meth:`_source_absent`): its name is not listed in
        the directory it would be in, or not found there (ENOENT), asked
        through the runtime's wrapper and without ``sudo``. Anything else is not absent, a path not
        absolute and normalised included. ``destroy`` retires a storage pool
        only once its target is (#277).
        """
        return self._source_absent(path)

    def _read_backing_chain(self, reads: _ChainReads, source: str
                            ) -> tuple[list[dict] | None, str]:
        """
        ``qemu-img info --backing-chain`` of *source*, head first, or
        ``None`` when it cannot be read or its answer is not a non-empty
        list of images that each name their file; with why it is ``None``,
        in short (``""`` otherwise): ``qemu-img``'s error, and whether
        libvirt could not read it either, and at which step. ``-U`` reads
        images a running guest holds locked.

        When ``qemu-img`` ran as the user — its wrapper added no ``sudo`` —
        and could not open *source* because the user may not read it
        (:meth:`_source_unreadable`), the chain is read through libvirt
        instead (:meth:`_libvirt_backing_chain`), in the same shape: libvirt
        makes every clone disk a 0600 pool volume, owned by root or
        libvirt-qemu, and reads it as root (#221). A failure for any other
        reason — the file is readable, or ``qemu-img`` ran as root through
        ``sudo`` — is not second-guessed, and neither is an answer that does
        not parse: ``None``, as before.
        """
        qemu_img = (f"qemu-img info --backing-chain --output=json -U "
                    f"{shlex.quote(source)}")
        result = reads.cmd.execute_shell(qemu_img, warn=True)
        if not result.ok:
            why = _command_error(result)
            if (not reads.cmd.sudo_prefix(qemu_img)
                    and self._source_unreadable(reads, source)):
                chain, step = self._libvirt_backing_chain(reads, source)
                return chain, ("" if chain is not None else
                               f"{why}, and libvirt could not describe it "
                               f"either: {step}")
            return None, why
        unfollowed = "qemu-img printed no backing chain it can follow"
        try:
            chain = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None, unfollowed
        if isinstance(chain, dict):
            chain = [chain]
        if not isinstance(chain, list) or not chain:
            return None, unfollowed
        for image in chain:
            if not isinstance(image, dict):
                return None, unfollowed
            filename = image.get('filename')
            if not isinstance(filename, str) or not filename:
                return None, unfollowed
        return chain, ""

    def _source_unreadable(self, reads: _ChainReads, path: str) -> bool:
        """
        Whether *path* exists and may not be read by whoever ``qemu-img``
        runs as when its wrapper adds no ``sudo``.

        Asked, like :meth:`_source_absent`, through the same command wrapper
        ``qemu-img`` runs through, never with ``sudo`` — so under the
        docker-compose runtime it is answered inside the runtime container —
        and only from the probe's own positive answer
        (:func:`_unreadable_probe`), never from ``qemu-img``'s error text.
        """
        result = reads.probe.execute_shell(_unreadable_probe(path), warn=True)
        return bool(result.ok) and (result.stdout or "").strip() == _UNREADABLE

    def _libvirt_backing_chain(self, reads: _ChainReads, source: str
                               ) -> tuple[list[dict] | None, str]:
        """
        The backing chain of *source*, head first, read through libvirt:
        each layer from ``virsh vol-dumpxml``, its pool refreshed first
        (:meth:`_libvirt_image`), following ``<backingStore>`` down to the
        image built on nothing — in the shape :meth:`_read_backing_chain`
        returns.

        Each pool this chain reads is refreshed once, for all its layers in
        that pool, and for this chain only: a refresh made for another
        source's chain could predate a rebase of this one's image (#221
        review R1).

        Returns:
            ``(chain, "")``, or ``(None, why)`` when libvirt cannot describe
            it, *why* saying at which layer and step: a layer is not a
            storage-pool volume, its pool cannot be refreshed, its
            description cannot be read, or the chain loops or runs deeper
            than :data:`_MAX_CHAIN_DEPTH` layers.
        """
        chain: list[dict] = []
        refreshed: dict[str, bool] = {}
        path: str | None = source
        while path is not None:
            if (len(chain) == _MAX_CHAIN_DEPTH
                    or any(image["filename"] == path for image in chain)):
                self.logger.debug(
                    f"the backing chain of {source} loops or runs deeper "
                    f"than {_MAX_CHAIN_DEPTH} layers at {path}")
                return None, (f"its chain loops or runs deeper than "
                              f"{_MAX_CHAIN_DEPTH} layers at {path}")
            image, step = self._libvirt_layer(reads, path, refreshed)
            if image is None:
                return None, (step if path == source
                              else f"its backing file {path}: {step}")
            chain.append(image)
            path = image.get("full-backing-filename")
        return chain, ""

    def _libvirt_image(self, reads: _ChainReads, path: str,
                       refreshed: dict[str, bool]) -> dict | None:
        """:meth:`_libvirt_layer`'s layer alone, ``None`` when it gave
        none."""
        return self._libvirt_layer(reads, path, refreshed)[0]

    def _libvirt_layer(self, reads: _ChainReads, path: str,
                       refreshed: dict[str, bool]
                       ) -> tuple[dict | None, str]:
        """
        One layer of a chain, *path*, as libvirt describes it: the pool
        that holds it (``virsh vol-pool``), refreshed — once per chain,
        *refreshed* recording which pools this chain's read refreshed —
        because libvirt describes a file as its pool last saw it (an image
        rebased since still shows its old backing file until then), then
        ``virsh vol-dumpxml`` (:func:`_volume_image`): ``(layer, "")``, or
        ``(None, why)`` saying which step failed.

        A file made since its pool was last refreshed — the overlay a
        snapshot adds, which nothing refreshes a pool for — is in no pool
        until then. The pool on its directory (:meth:`_ChainReads.pool_on`)
        is refreshed, and libvirt must then list the file (``vol-pool``
        again); one it still does not, or in a directory no pool is on, is
        no pool volume.
        """
        pool = reads.pool_of(path)
        if pool is None:
            holder = reads.pool_on(os.path.dirname(path))
            if holder is not None and reads.refresh(holder, refreshed):
                pool = reads.pool_of(path)
        if pool is None:
            self.logger.debug(
                f"{path} is not a storage-pool volume libvirt lists")
            return None, "libvirt lists it in no storage pool"
        if not reads.refresh(pool, refreshed):
            self.logger.debug(f"could not refresh storage pool {pool}, "
                              f"which holds {path}")
            return None, (f"storage pool {pool}, which holds it, could not "
                          f"be refreshed")
        dumped = reads.virsh.execute("vol-dumpxml", path, warn=True)
        image = _volume_image(dumped.stdout or "", path) if dumped.ok else None
        if image is None:
            self.logger.debug(f"libvirt gave no description of {path}: "
                              f"{(dumped.stderr or '').strip()}")
            return None, ("virsh vol-dumpxml gave no description of it"
                          + (f" ({_command_error(dumped)})"
                             if not dumped.ok else ""))
        return image, ""

    def _backing_chain_files(self, reads: _ChainReads, source: str
                             ) -> tuple[list[str] | None, str]:
        """
        *source* and every image below it — the images and the backing
        files they name — each as it was named (by the domain, ``qemu-img``
        or libvirt), or ``None`` when the chain cannot be read; with why it
        cannot (see :meth:`_read_backing_chain`).

        Not resolved here: a resolved path is only as good as the lookups on
        the way, and one the user may not make can turn it into the name of
        another file (:meth:`_identify`), so each name is kept as given and
        resolved where it is recorded.
        """
        images, why = self._read_backing_chain(reads, source)
        if images is None:
            return None, why
        names = {source}
        for image in images:
            names.add(image['filename'])
            backing = image.get('full-backing-filename')
            if isinstance(backing, str) and backing:
                names.add(backing)
        return sorted(names), ""

    def start_vm(self, vm_name: str) -> bool:
        """
        Start a VM.

        Args:
            vm_name: Name of the VM to start

        Returns:
            True if successful, False otherwise
        """

        try:
            virsh = VirshCommand(provider_config=self.provider_config)

            # check if the vm is already running
            result = virsh.execute("domstate", vm_name, warn=True)
            if result.ok and "running" in result.stdout:
                # the outcome, as "started successfully" below is
                self.logger.status(f"vm {vm_name} is already running")
                return True

            # a domain holding a managed save comes back from it on start,
            # its clock behind by as long as it was saved (#275)
            saved = self.has_managed_save(vm_name) is True
            saved_at = self._managed_save_time(virsh, vm_name) if saved else None

            # try to start the VM
            result = virsh.execute("start", vm_name)

            if not result.ok:
                self.logger.error(f"failed to start VM {vm_name}: {result.stderr}")
                return False

            # verify that VM is running
            verify_result = virsh.execute("domstate", vm_name)

            if "running" in verify_result.stdout:
                self.logger.status(f"vm {vm_name} started successfully")
                if saved:
                    self._set_guest_clock(virsh, vm_name, stopped_at=saved_at,
                                          came_back_from="its managed save")
                return True
            else:
                self.logger.error(
                    f"vm {vm_name} did not start properly. current state: {verify_result.stdout}")
                return False

        except Exception as exc:
            import traceback
            self.logger.error(f"error starting vm {vm_name}: {exc}")
            self.logger.error(traceback.format_exc())
            return False

    def configure_vm_network_interfaces(self,
                                       vm_name: str,
                                       network_adapters: list[dict[str, Any]]) -> bool:
        """
        Configure all network interfaces for a VM.

        Args:
            vm_name: Name of the VM
            network_adapters: List of network adapter configurations

        Returns:
            True if all adapters were configured successfully, False otherwise
        """
        network_interface = NetworkInterface(
            vm_name=vm_name,
            provider_config=self.provider_config)

        success = True
        for i, adapter_config in enumerate(network_adapters):
            self.logger.info(f"configuring network interface {i+1} for vm {vm_name}")

            if not network_interface.configure_from_config(adapter_config):
                self.logger.error(f"failed to configure network interface {i+1} for vm {vm_name}")
                success = False
            else:
                self.logger.info(
                    f"successfully configured network interface {i+1} for vm {vm_name}")

        return success

    def configure_vm_disks(self,
                           vm_name: str,
                           disks: list[dict[str, Any]],
                           workdir: str,
                           disk_prefix: str = "") -> bool:
        """
        Configure all disks for a VM.

        Args:
            vm_name: the name of the VM
            disks: the list of disk configurations
            workdir: the working directory for disk images
            disk_prefix: the prefix to add to disk image filenames

        Returns:
            True if all disks were configured successfully, False otherwise
        """
        disk_manager = DiskManager(vm_name=vm_name, provider_config=self.provider_config)
        # the processes below record their disks on the one domain: each
        # write reads the records and writes them back with one added, so
        # two at once keep only one unless they take turns (#215)
        disk_manager.records_lock = Lock()
        result_queue: Queue = Queue()

        def _configure(i, disk_config):
            self.logger.info(f"configuring disk {i+1} for VM {vm_name}")
            with interrupt_on_signals(worker=True):
                try:
                    ok = disk_manager.configure_from_disk_config(
                        disk_config=disk_config,
                        workdir=workdir,
                        disk_prefix=disk_prefix
                    )
                except KeyboardInterrupt:
                    # stopped, its command too: no result, and no traceback
                    sys.exit(128 + signal.SIGINT)
            result_queue.put((i, ok))
            if ok:
                self.logger.info(f"successfully configured disk {i+1} for vm {vm_name}")
            else:
                self.logger.error(f"failed to configure disk {i+1} for vm {vm_name}")

        processes = [
            Process(target=_configure, args=(i, disk_config))
            for i, disk_config in enumerate(disks)
        ]
        try:
            [p.start() for p in processes]
            [p.join() for p in processes]
        except BaseException:
            # a Ctrl-C: the workers stop too, their commands first, rather
            # than configure disks on their own once boxman has gone (#294)
            stop_workers(processes)
            raise

        success = True
        for _ in range(len(disks)):
            _, ok = result_queue.get()
            if not ok:
                success = False

        return success

    def configure_vm_cdroms(self,
                            vm_name: str,
                            cdroms: list[dict[str, Any]]) -> bool:
        """
        Configure all CDROM devices for a VM.

        They are attached in the declared order, and every target the list
        names explicitly is reserved first, so an entry without a target
        never takes one a later entry names (#217).

        Args:
            vm_name: Name of the VM
            cdroms: List of CDROM configurations

        Returns:
            True if all CDROMs were configured successfully, False otherwise
        """
        cdrom_manager = CDROMManager(vm_name=vm_name, provider_config=self.provider_config)
        reserved = explicit_cdrom_targets(cdroms)
        success = True
        for i, cdrom_config in enumerate(cdroms):
            self.logger.info(
                f"configuring CDROM {i+1} ('{cdrom_config.get('name', '?')}') "
                f"for VM {vm_name}")
            if not cdrom_manager.configure_from_config(cdrom_config, reserved=reserved):
                self.logger.error(
                    f"failed to configure CDROM {i+1} for VM {vm_name}")
                success = False
            else:
                self.logger.info(
                    f"successfully configured CDROM {i+1} for VM {vm_name}")
        return success

    def update_vm_cdroms(self,
                         vm_name: str,
                         new_cdroms: list[dict[str, Any]],
                         removed_cdroms: list[dict[str, Any]],
                         changed_cdroms: list[dict[str, Any]],
                         vm_active: bool) -> bool:
        """
        Apply CDROM changes: attach new and swap changed, then detach removed.

        Order and gating matter more here than they look. The old order was
        attach, detach, swap, and a failed attach only set a flag — so the
        guest's install ISO was detached even though the attach meant to
        replace it had already failed, leaving it with no media at all
        (#164 FB-5).

        Now everything that adds media is validated before anything is
        mutated, applied first, and removals happen last and only if nothing
        before them failed. Several virsh calls cannot be made atomic, so a
        partial application is reported as one rather than dressed up as a
        rollback.

        On an active domain a drive is added or removed in the persistent
        definition alone: libvirt cannot hot-plug or hot-unplug an IDE or
        SATA drive and refuses the live change whole, which failed the
        update (#222). The guest sees it at its next boot, and
        :meth:`cdroms_pending`, asked after this, is what reports the
        restart. Media is still changed live.

        Args:
            vm_name: Full VM domain name
            new_cdroms: CDROM configs to attach
            removed_cdroms: CDROM entries to detach (dicts with 'target',
                            and 'config_only' for a drive only the
                            persistent definition holds)
            changed_cdroms: CDROM entries with changed source
                            (dicts with 'target' and 'source', and
                            'config_only' as for a removal)
            vm_active: Whether the domain is active — *not* merely running;
                       see :meth:`VMStateDiffer.domain_is_active`

        Returns:
            True if all operations succeeded, False otherwise
        """
        cdrom_manager = CDROMManager(vm_name=vm_name, provider_config=self.provider_config)

        def _usable(source) -> bool:
            return bool(source) and os.path.isfile(
                os.path.abspath(os.path.expanduser(source)))

        # 1. Validate every addition and replacement up front. A missing ISO
        #    found halfway through leaves the guest in a state nobody asked
        #    for.
        problems = []
        for entry in new_cdroms:
            if not _usable(entry.get('source')):
                problems.append(
                    f"cdrom '{entry.get('name', '?')}' has no usable source "
                    f"({entry.get('source') or 'none given'})")
        for entry in changed_cdroms:
            if not entry.get('target'):
                problems.append(f"cdrom media change with no target: {entry}")
            elif not _usable(entry.get('source')):
                problems.append(
                    f"cdrom media change on {entry['target']} has no usable "
                    f"source ({entry.get('source') or 'none given'})")

        if problems:
            for problem in problems:
                self.logger.error(f"{vm_name}: {problem}")
            self.logger.error(
                f"refusing to change CDROMs on {vm_name}: nothing was "
                f"attached, changed or detached")
            return False

        success = True

        # 2. Additions and media replacements. Additions go in the declared
        #    order, with every target they name explicitly reserved first,
        #    so one without a target never takes a later one's (#217).
        reserved = explicit_cdrom_targets(new_cdroms)
        for cdrom_config in new_cdroms:
            name = cdrom_config.get('name', '?')
            self.logger.info(f"attaching new CDROM '{name}' to VM {vm_name}")
            if not cdrom_manager.configure_from_config(
                    cdrom_config, reserved=reserved, domain_active=vm_active):
                self.logger.error(f"failed to attach CDROM '{name}' to {vm_name}")
                success = False

        for entry in changed_cdroms:
            target = entry['target']
            source = entry['source']
            self.logger.info(
                f"changing CDROM media on {target} to {source} on VM {vm_name}")
            # a drive the guest does not have yet: `--live` fails for it
            live = vm_active and not entry.get('config_only')
            if not cdrom_manager.change_media(target, source, live=live):
                self.logger.error(
                    f"failed to change CDROM media on {target} on {vm_name}")
                success = False

        # 3. Removals, and only if everything above worked.
        if not success:
            if removed_cdroms:
                self.logger.error(
                    f"not detaching any CDROM from {vm_name}: an earlier "
                    f"attach or media change failed, and removing media now "
                    f"would leave the guest with none")
            return False

        for entry in removed_cdroms:
            target = entry['target']
            self.logger.info(f"detaching CDROM {target} from VM {vm_name}")
            if not cdrom_manager.detach_cdrom(
                    target, domain_active=vm_active,
                    in_guest=not entry.get('config_only')):
                self.logger.error(f"failed to detach CDROM {target} from {vm_name}")
                success = False

        return success

    def configure_vm_shared_folders(self,
                                    vm_name: str,
                                    shared_folders: list[dict[str, Any]]) -> bool:
        """
        Configure all shared folders for a VM.

        Args:
            vm_name: Name of the VM
            shared_folders: List of shared folder configurations

        Returns:
            True if all shared folders were configured successfully, False otherwise
        """
        folder_manager = SharedFolderManager(
            vm_name=vm_name, provider_config=self.provider_config)
        success = True
        for i, folder_config in enumerate(shared_folders):
            name = folder_config.get('name', '?')
            self.logger.info(
                f"configuring shared folder {i+1} ('{name}') for VM {vm_name}")
            result = folder_manager.configure_from_config(folder_config)
            if not result['success']:
                self.logger.error(
                    f"failed to configure shared folder '{name}' for VM {vm_name}")
                success = False
            else:
                if result.get('restart_needed'):
                    self.logger.info(
                        f"shared folder '{name}' configured for VM {vm_name} "
                        f"(restart needed)")
                else:
                    self.logger.info(
                        f"successfully configured shared folder '{name}' "
                        f"for VM {vm_name}")
        return success

    def update_vm_shared_folders(self,
                                 vm_name: str,
                                 new_folders: list[dict[str, Any]],
                                 removed_folders: list[dict[str, Any]],
                                 changed_folders: list[dict[str, Any]],
                                 vm_running: bool) -> dict[str, Any]:
        """
        Apply shared folder changes: attach new, detach removed, re-attach changed.

        Args:
            vm_name: Full VM domain name
            new_folders: Folder configs to attach
            removed_folders: Folder entries to detach (dicts with 'name', 'host_path')
            changed_folders: Folder configs with changed host_path or readonly
            vm_running: Whether the VM is currently running

        Returns:
            Dict with 'success' (bool) and 'restart_needed' (bool)
        """
        folder_manager = SharedFolderManager(
            vm_name=vm_name, provider_config=self.provider_config)
        success = True
        restart_needed = False

        for folder_config in new_folders:
            name = folder_config.get('name', '?')
            self.logger.info(f"attaching new shared folder '{name}' to VM {vm_name}")
            result = folder_manager.configure_from_config(folder_config)
            if not result['success']:
                self.logger.error(
                    f"failed to attach shared folder '{name}' to {vm_name}")
                success = False
            if result.get('restart_needed'):
                restart_needed = True

        for entry in removed_folders:
            name = entry['name']
            host_path = entry.get('host_path', '')
            readonly = entry.get('readonly', False)
            self.logger.info(f"detaching shared folder '{name}' from VM {vm_name}")
            result = folder_manager.detach_shared_folder(name, host_path, readonly)
            if not result['success']:
                self.logger.error(
                    f"failed to detach shared folder '{name}' from {vm_name}")
                success = False
            if result.get('restart_needed'):
                restart_needed = True

        for folder_config in changed_folders:
            name = folder_config.get('name', '?')
            self.logger.info(
                f"updating shared folder '{name}' on VM {vm_name}")
            # Detach the old version first. From the **persistent**
            # definition: that is what holds the target, and an attachment
            # that fell back to config-only is not in the live view at all
            # -- so the old entry was not found, the detach was skipped,
            # and the re-attach hit an occupied persistent target and was
            # rejected (#164 C1 review round 2, finding 4).
            current_folders = folder_manager.get_attached_shared_folders(
                inactive=True)
            current = next((f for f in current_folders if f['name'] == name), None)
            if current is None:
                current = next(
                    (f for f in folder_manager.get_attached_shared_folders()
                     if f['name'] == name), None)
            if current:
                detach_result = folder_manager.detach_shared_folder(
                    name, current['host_path'], current['readonly'])
                if not detach_result['success']:
                    self.logger.error(
                        f"failed to detach old shared folder '{name}' from {vm_name}")
                    success = False
                    continue
                if detach_result.get('restart_needed'):
                    restart_needed = True

            # Attach the new version
            result = folder_manager.configure_from_config(folder_config)
            if not result['success']:
                self.logger.error(
                    f"failed to re-attach shared folder '{name}' to {vm_name}")
                success = False
            if result.get('restart_needed'):
                restart_needed = True

        return {'success': success, 'restart_needed': restart_needed}

    @staticmethod
    def _ssh_usable_address(raw_address: str) -> str | None:
        """
        The address of a ``domifaddr`` row, when ssh can be pointed at it.

        Only routable IPv4 addresses: loopback (127.x), link-local IPv6
        (fe80::) and any other IPv6 address are not useful SSH targets.
        """
        if raw_address.startswith('N/A') or raw_address == '-':
            return None
        ip_address = raw_address.split('/')[0]
        if (not ip_address
                or ':' in ip_address                 # skip IPv6
                or ip_address.startswith('127.')):   # skip loopback
            return None
        return ip_address

    def _nic_macs(self, virsh, vm_name: str) -> list[tuple[str, str]]:
        """
        Each NIC of *vm_name* as ``domiflist`` lists it: the network it is
        on and its MAC, lower case. Empty when the list cannot be read.
        """
        iflist = virsh.execute("domiflist", vm_name, hide=True, warn=True)
        if not iflist.ok:
            self.logger.debug(
                f"domiflist failed for {vm_name}: {iflist.stderr.strip()}")
            return []
        return [(row.source, row.mac.lower())
                for row in parse_domiflist(iflist.stdout) if row.mac != '-']

    def get_vm_ip_addresses(self, vm_name: str,
                            network: str | None = None,
                            skip_networks=()) -> dict[str, str]:
        """
        Get the IP addresses of a VM.

        Tries domifaddr sources in order: lease → arp → agent.
        The default 'lease' source reads dnsmasq DHCP files and can return
        empty even when the VM has an IP (e.g. if cloud-init configured the
        address before the lease was recorded).  Falling back to 'arp' and
        'agent' ensures we find the address regardless of how it was assigned.

        The first source that reports any address answers for the VM, with
        every address it reports. That is not always the address the VM is
        reached at: a NIC with a fixed address is up at boot, before the
        DHCP lease of another NIC exists, and for that moment 'lease' is
        empty and the guest agent reports the fixed address alone.

        So with *network*, only the VM's first NIC on that libvirt network
        counts. Its MAC is read from ``domiflist``, and each source in turn
        is asked for the addresses of that MAC: an address another NIC has
        does not answer for it, and one only the guest agent reports for it
        (a static address on that network) is found. A VM with no NIC on
        *network* is answered as with no *network*.

        Where every NIC counts, the NICs on the networks *skip_networks*
        names do not: an address on a ``mode: isolated`` network is on a
        segment the host has no address on, and is never one it reaches.
        They are found by MAC, as for *network*.

        Args:
            vm_name: Name of the VM
            network: The libvirt network whose NIC to answer for.
            skip_networks: The libvirt networks whose NICs' addresses do
                not count.

        Returns:
            Dictionary mapping interface names to IP addresses
        """
        try:
            # use virsh commands to get domain info
            virsh = VirshCommand(provider_config=self.provider_config)

            # first check if the vm is running. Not a warning: this is asked
            # once per round of the IP wait and again by each ssh step, so a
            # stopped VM repeated it long after the wait had said it
            # stopped. The callers say so once, where it matters: the wait
            # when a VM stops, the ssh config and key steps for a VM that is
            # not running, and connect_info in its summary.
            result = virsh.execute("domstate", vm_name, warn=True)
            if not result.ok or "running" not in result.stdout:
                self.logger.debug(f"the vm {vm_name} is not running, cannot get the ip addresses")
                return {}

            mac = None
            passed_over: set[str] = set()
            if network is not None or skip_networks:
                nics = self._nic_macs(virsh, vm_name)
                passed_over = {nic_mac for source, nic_mac in nics
                               if source in skip_networks}
            if network is not None:
                mac = next((nic_mac for source, nic_mac in nics
                            if source == network), None)
                if mac is None:
                    self.logger.debug(
                        f"{vm_name} has no NIC on {network} that domiflist "
                        f"shows; taking the first address any source reports")

            # Try each source in order; return the first non-empty result.
            for source in ('lease', 'arp', 'agent'):
                result = virsh.execute("domifaddr", vm_name, f"--source={source}", warn=True)
                if not result.ok:
                    self.logger.debug(
                        f"domifaddr --source={source} failed for {vm_name}: {result.stderr.strip()}")
                    continue
                addrs: dict[str, str] = {}
                for row in parse_domifaddr(result.stdout):
                    ip_address = self._ssh_usable_address(row.address)
                    if ip_address is None:
                        continue
                    if mac is None:
                        # every interface's address, as it always was; a
                        # further address of an interface is not taken
                        if (not row.continued and row.name
                                and row.mac not in passed_over):
                            addrs[row.name] = ip_address
                    elif row.mac == mac:
                        addrs.setdefault(row.name, ip_address)
                if addrs:
                    self.logger.debug(
                        f"got ip addresses for {vm_name} via source '{source}': {addrs}")
                    return addrs

            return {}

        except Exception as exc:
            import traceback
            self.logger.error(f"error getting ip addresses for vm {vm_name}: {exc}")
            self.logger.debug(traceback.format_exc())
            return {}

    ### snapshots
    def snapshot_take(self,
                      vm_name=None,
                      vm_dir=None,
                      snapshot_name=None,
                      description=None,
                      compress_memory: bool = False,
                      compress_level: int = 3,
                      force: bool = False,
                      disk_dir: str | None = None):
        """
        Create a snapshot of a specific VM

        Args:
            vm_name (str, optional): Full name of the VM to snapshot
            vm_dir (str): Directory the memory image is written to (the
                cluster's ``memory_snapshot_dir``, by default its workdir)
            disk_dir: Directory the disk overlays are created in (the
                cluster's ``disk_snapshot_dir``); ``None``, beside their
                disks
            snapshot_name (str): Name for the snapshot
            description (str, optional): Description for the snapshot
            compress_memory: zstd-compress the memory ``.raw`` file after
                a successful snapshot. The next ``snapshot restore``
                decompresses it transparently.
            compress_level: zstd level (default 3).
            force: overwrite an existing snapshot of the same name (and
                clear any leftover overlay/memory files from a prior
                deletion) instead of failing on a name collision.

        Returns:
            bool: True if successful, False otherwise
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        self.logger.info(f"processing the vm: {vm_name}")

        return snapshot_mgr.create_snapshot(
            vm_name=vm_name,
            vm_dir=vm_dir,
            snapshot_name=snapshot_name,
            description=description,
            compress_memory=compress_memory,
            compress_level=compress_level,
            force=force,
            paths_in_use=self.disk_paths_in_use,
            recorded_in_use=lambda: self.snapshot_files_in_use(
                overlays_too=disk_dir is not None),
            disk_dir=disk_dir,
            files_in_use=self.files_in_use)

    def ensure_pool_on(self, directory: str, name: str) -> str | None:
        """
        An active storage pool on *directory* — the one there, or a new
        one named *name* — or ``None``, the reason in a warning
        (:func:`storage_pools.ensure_pool_on`).
        """
        return ensure_pool_on(VirshCommand(provider_config=self.provider_config),
                              directory, name)

    def ensure_memory_snapshot_dir(self, path: str, *,
                                   config) -> set[tuple[int, int]]:
        """
        Make the ``memory_snapshot_dir`` *path* when it is missing, ``0700``
        (:meth:`.snapshot_dirs.SnapshotDirs._ensure_memory_snapshot_dir`),
        never a cluster workdir of *config*, the project's config, with it.

        Returns:
            The identities of the directories it made.
        """
        from .snapshot_dirs import SnapshotDirs
        return SnapshotDirs(self.logger, config)._ensure_memory_snapshot_dir(
            path)

    def ensure_disk_snapshot_dir(self, path: str, cluster_name: str,
                                 made_for_memory: set[tuple[int, int]], *,
                                 config, cluster_memory_snapshot_dirs,
                                 session_for_cluster) -> None:
        """
        Make the ``disk_snapshot_dir`` *path* of *cluster_name* when it is
        missing, ``0711``, and see to a storage pool on it
        (:meth:`.snapshot_dirs.SnapshotDirs._ensure_disk_snapshot_dir`). The
        project's config (*config*), the manager's reader of every
        cluster's ``memory_snapshot_dir`` and its session of a cluster are
        handed in, each asked where it is needed.
        """
        from .snapshot_dirs import SnapshotDirs
        SnapshotDirs(self.logger, config, cluster_memory_snapshot_dirs,
                     session_for_cluster)._ensure_disk_snapshot_dir(
            path, cluster_name, made_for_memory)

    def snapshot_log_data(self, vm_name: str) -> dict:
        """
        Return data for ``boxman snapshot log`` aggregation:
        ``{'chain': [...detailed snapshot dicts in chain order...],
            'current': name | None}``.

        Raises:
            SnapshotError: the VM's snapshot list could not be read
                (:meth:`SnapshotManager.list_snapshots_detailed`).
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        return {
            'chain': snapshot_mgr.list_snapshots_detailed(vm_name),
            'current': snapshot_mgr.get_latest_snapshot(vm_name),
        }

    def compress_snapshots_memory(self,
                                  vm_name: str,
                                  level: int = 3,
                                  decompress: bool = False
                                  ) -> tuple[int, int, list[str]]:
        """
        Compress (or decompress, if ``decompress=True``) every snapshot's
        memory ``.raw`` file for *vm_name*. Returns ``(processed, total,
        failures)``, *failures* saying what could not be read or converted
        (:meth:`SnapshotManager.compress_all_memory`).
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        if decompress:
            return snapshot_mgr.decompress_all_memory(vm_name)
        return snapshot_mgr.compress_all_memory(vm_name, level=level)

    def snapshot_list(self, vm_name=None):
        """
        List snapshots for VMs in the specified cluster or all clusters.

        Args:
            cluster_name (str, optional): Name of the cluster. If None, all clusters.
            vm_name (str, optional): Name of the VM. If None, all VMs in cluster(s).

        Returns:
            list: The VM's snapshots, or ``None`` when they could not be
            read (an error says why; nothing claims it has none).
        """
        self.logger.info(f"list the snapshots for the vm: {vm_name}")
        snapshot_mgr = SnapshotManager(self.provider_config)
        snapshots = snapshot_mgr.list_snapshots(vm_name)
        if snapshots is None:
            return None
        if not snapshots:
            self.logger.status("  (no snapshots)")
        readable = [s for s in snapshots if not s.get('unreadable')]
        for snapshot in readable:
            # restoring a snapshot that saved no memory leaves the vm shut
            # off, which is worth knowing before restoring it
            kind = " (disk only)" if snapshot.get('disk_only') else ""
            self.logger.status(
                f"  Snapshot: {snapshot['name']} - Description: "
                f"{snapshot['description']}{kind}")

        # an incomplete list is a failed one (the error names what is missing)
        return readable if len(readable) == len(snapshots) else None

    def snapshot_has_memory(self, vm_name: str,
                            snapshot_name: str) -> bool | None:
        """
        Whether *snapshot_name* captured the guest's memory.

        ``virsh snapshot-info`` reports the domain state the snapshot holds:
        'running' or 'paused' carry a memory image, while 'shutoff' and
        'disk-snapshot' do not.

        Returns ``None`` when the question could not be answered — which is
        not ``False``, because "no memory" is what makes a revert conflict
        with managed saved state, and guessing it either way is wrong
        (#164 FB-3).
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        info = snapshot_mgr.snapshot_info(vm_name, snapshot_name)
        if not info:
            return None
        state = (info.get('state') or '').strip().lower()
        if not state:
            return None
        return state in ('running', 'paused')

    def snapshot_memory_images(self, vm_name: str) -> dict[str, str] | None:
        """
        The memory file libvirt recorded for each of *vm_name*'s snapshots
        that saved one, by snapshot name; ``None`` when they cannot all be
        read (:meth:`SnapshotManager.memory_images`).
        """
        return SnapshotManager(self.provider_config).memory_images(vm_name)

    def snapshot_overlay_files(self,
                               vm_name: str) -> dict[str, list[str]] | None:
        """
        The external overlays libvirt recorded for each of *vm_name*'s
        snapshots that created any, by snapshot name; ``None`` when they
        cannot all be told (:meth:`SnapshotManager.overlay_files`).
        """
        return SnapshotManager(self.provider_config).overlay_files(vm_name)

    @read_cache.fresh
    def snapshot_files_in_use(self,
                              overlays_too: bool = True) -> FilesInUse | None:
        """
        The files the snapshots of every defined domain record — each
        memory image as libvirt recorded it, with the ``.raw.zst``
        compression leaves beside it, and, *overlays_too*, each external
        overlay — mapped,
        as :meth:`disk_paths_in_use` maps files, by path and by identity to
        the domain. A teardown or a ``snapshot take --force`` that removes
        a memory image, or a file in a disk_snapshot_dir, must not remove
        one of these: two domains' snapshots can record one path, in a
        directory their clusters share, when one VM's full name begins with
        the other's (``v`` taking ``x.s1`` and ``v.x`` taking ``s1`` both
        name the overlay ``v.x.s1``), and an overlay no domain runs on any
        more is still its snapshot's — and so is everything it is built on
        (:meth:`backing_chains`). Without a disk_snapshot_dir the
        memory images alone are asked about, as before overlays could be
        there: an overlay whose identity cannot be read fails no such scan.

        No domain is left out, not even by the name of the VM being torn
        down: that one is undefined by the time this is asked, so a domain
        listed under its name is another one, renamed to it since. A VM
        clearing a leftover for ``--force`` reads its own snapshots too: the
        one of that name is gone by then, and no other records the file.
        Each domain is read by the UUID the listing gave, not by its name: a
        domain renamed meanwhile, and its old name taken by another, would
        otherwise answer for the newcomer.

        Fails closed: ``None`` when the domain list cannot be read, or the
        snapshots of a domain cannot, or a recorded overlay's chain cannot
        — unless it went away meanwhile
        (:meth:`_raise_if_gone`) — or a file's identity cannot be read
        other than for naming no file.

        The domains are read side by side, and what each records taken in
        listing order, as :meth:`disk_paths_in_use` takes them.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        listing = virsh.execute("list", "--all", "--uuid", "--name",
                                warn=True)
        if not listing.ok:
            return None
        domains = _listed_domains(listing.stdout)
        if domains is None:
            return None
        snapshots = SnapshotManager(self.provider_config)

        def read(entry: tuple[str, str]) -> FilesInUse | None:
            domain, uuid = entry
            files = snapshots.recorded_files(uuid)
            if files is None:
                self._raise_if_gone(virsh, domain, uuid)
                return None
            images, overlays, unnamed = files
            if overlays_too and unnamed:
                return None     # an overlay of its somewhere unknown
            paths = [path for image in images.values()
                     for path in (image, f"{image}.zst")]
            its_overlays = ([path for layers in overlays.values()
                             for path in layers] if overlays_too else [])
            if its_overlays:
                # and what they are built on: an inactive overlay of another
                # domain can be built on this one's files, and needs them
                chains = self.backing_chains(its_overlays)
                if chains is None:
                    return None
                paths += [*its_overlays, *(layer for chain in chains.values()
                                           for layer in chain)]
            found = FilesInUse()
            self._record_in_use(found, domain, paths)
            return found

        recorded = FilesInUse()
        with InOrder(read, domains, self._scan_workers()) as outcomes:
            for outcome in outcomes:
                try:
                    found = outcome.result()
                except _DomainGoneError:
                    continue
                except _DomainRenamedError:
                    return None
                except _ScanFailedError as failed:
                    # said once, here, as the first domain listed decides,
                    # and once per command (_name_blocker)
                    self._name_blocker(failed.failure.warning(
                        RECORDED_KEPT))
                    return None
                if found is None:
                    return None
                _merge_in_use(recorded, found)
        return recorded

    @read_cache.keeping
    def snapshot_restore(self, vm_name, snapshot_name=None):
        """
        Restore a VM to a specific snapshot.

        If snapshot_name is None, the current (latest) snapshot is used.

        It keeps its reads of the VM's snapshots and persistent definition
        (:mod:`.read_cache`): one made again with nothing run in between is
        answered from the first, the snapshots' XML after the revert, say,
        read for the backup's inventory and again for the CD-ROM put-back.

        Args:
            vm_name (str): Name of the VM to revert
            snapshot_name (str, optional): Name of the snapshot to revert to

        Returns:
            bool: True if successful, False otherwise
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        if snapshot_name is None:
            snapshot_name = snapshot_mgr.get_latest_snapshot(vm_name)
            if snapshot_name is None:
                self.logger.error(f"no snapshots found for vm {vm_name}")
                return False
            self.logger.info(f"restoring latest snapshot '{snapshot_name}' for vm {vm_name}")
        else:
            self.logger.info(f"reverting the vm {vm_name} to snapshot {snapshot_name}")
        # the clock is set as soon as the CDROMs are back on their ISOs,
        # the last step that pauses the guest
        return snapshot_mgr.snapshot_restore(
            vm_name, snapshot_name, paths_in_use=self.disk_paths_in_use,
            after_media=lambda: self._set_clock_after_revert(
                snapshot_mgr, vm_name, snapshot_name),
            files_in_use=self.files_in_use)

    def remove_pending_iso_overlays(self, vm_name: str, scan=None,
                                    gone: bool = False, only=None):
        """
        Remove the overlays of its CDROM images that restores of *vm_name*
        left for later, once nothing uses them
        (:meth:`SnapshotManager.remove_pending_iso_overlays`), asking
        :meth:`files_in_use` once for all of them; with *gone*, its domain
        is confirmed undefined. *scan* is the in-use scan to ask, a
        teardown's shared with its storage removal, or ``snapshot prune``'s
        shared by its VMs; by default a scan of its own
        (:meth:`disk_paths_in_use`). *only* limits it to the chains topped
        by those overlays. Returns what was removed and what was kept
        (``IsoOverlayRemoval``).
        """
        return SnapshotManager(
            self.provider_config).remove_pending_iso_overlays(
                vm_name, lambda paths: self.files_in_use(paths, scan=scan),
                gone=gone, only=only)

    def _set_clock_after_revert(self, snapshot_mgr: SnapshotManager,
                                vm_name: str, snapshot_name: str) -> None:
        """
        Set the guest's clock from the host's after a revert to a snapshot
        that saved its memory (#275).

        The guest carries on from the instant the snapshot was taken, so
        its clock is behind by the snapshot's age. A snapshot that saved no
        memory leaves the VM shut off, and its guest reads the time when it
        boots: nothing to do. One taken while paused comes back paused, and
        its clock is set when boxman resumes it (:meth:`resume_vm`).
        Housekeeping: nothing here fails the restore.
        """
        try:
            state, taken_at = snapshot_mgr.state_and_creation_time(
                vm_name, snapshot_name)
            if state == 'paused':
                self.logger.info(
                    f"vm {vm_name} came back paused, as snapshot "
                    f"'{snapshot_name}' was taken; boxman sets its clock "
                    f"when it resumes it (boxman control resume, boxman up)")
                return
            if state is not None and state != 'running':
                return
            virsh = VirshCommand(provider_config=self.provider_config)
            if state is None and not self._is_running(virsh, vm_name):
                # the snapshot could not be read: only a running guest says
                # it came back from memory
                return
        except Exception as exc:
            self.logger.warning(
                f"could not tell whether vm {vm_name} came back from saved "
                f"memory, so its clock was not set from the host's "
                f"({type(exc).__name__}: {exc})")
            return
        self._set_guest_clock(virsh, vm_name, stopped_at=taken_at,
                              came_back_from=f"snapshot '{snapshot_name}'")

    def _set_guest_clock(self, virsh, vm_name: str, *,
                         stopped_at: float | None = None,
                         came_back_from: str) -> bool:
        """:func:`set_guest_clock`, within *vm_name*'s
        :meth:`guest_clock_wait`."""
        return set_guest_clock(virsh, vm_name, stopped_at=stopped_at,
                               came_back_from=came_back_from,
                               wait=self.guest_clock_wait(vm_name),
                               logger=self.logger)

    def guest_clock_wait(self, vm_name: str) -> float:
        """
        How long a restore or resume of *vm_name* waits, at most, for its
        guest agent to set its clock (#275): the ``guest_clock_wait`` its
        VM sets, else its cluster's, else the provider's (conf.yml's
        ``provider.libvirt`` over boxman.yml's ``providers.libvirt``), else
        1 s. 0 looks at the agent's channel and asks once.

        A bad value is refused before any command runs
        (:meth:`validate_guest_clock_wait`); one met here all the same is
        warned about and the default used, since nothing about the clock
        may fail a restore.
        """
        settings = self._guest_clock_waits(vm_name)
        if not settings:
            return DEFAULT_WAIT_S
        where, value = settings[0]
        try:
            return parse_wait(value, where)
        except ConfigError as exc:
            self.logger.warning(f"{exc}; waiting {DEFAULT_WAIT_S:g} s")
            return DEFAULT_WAIT_S

    def validate_provider_config(self) -> None:
        """
        What the CLI asks of every session before any command runs: here,
        each ``guest_clock_wait`` (:meth:`validate_guest_clock_wait`).

        Raises:
            ConfigError: naming every bad one.
        """
        self.validate_guest_clock_wait()

    def validate_guest_clock_wait(self) -> None:
        """
        Refuse a ``guest_clock_wait`` that is not a number of seconds, 0 or
        more, wherever it is set, before any command runs.

        Raises:
            ConfigError: naming every bad one.
        """
        problems = []
        for where, value in self._guest_clock_waits():
            try:
                parse_wait(value, where)
            except ConfigError as exc:
                problems.append(str(exc))
        if problems:
            raise ConfigError("; ".join(problems))

    def _guest_clock_waits(self, vm_name: str | None = None
                           ) -> list[tuple[str, Any]]:
        """
        ``(where, value)`` for each ``guest_clock_wait`` that applies to
        *vm_name*, the most specific first: its VM's, its cluster's, the
        provider's. Every one set anywhere when *vm_name* is None.
        """
        config = self.config or {}
        prefix = f"bprj__{config.get('project')}__bprj_"
        found = []
        for cluster_name, cluster in (config.get('clusters') or {}).items():
            if not isinstance(cluster, dict):
                continue
            vms = dict(cluster.get('vms') or {})
            if vm_name is not None:
                vms = {name: vm for name, vm in vms.items()
                       if f"{prefix}{cluster_name}_{name}" == vm_name}
                if not vms:
                    continue        # not this cluster's VM
            for name, vm in vms.items():
                if isinstance(vm, dict) and WAIT_KEY in vm:
                    found.append(
                        (f"clusters.{cluster_name}.vms.{name}.{WAIT_KEY}",
                         vm[WAIT_KEY]))
            if WAIT_KEY in cluster:
                found.append((f"clusters.{cluster_name}.{WAIT_KEY}",
                              cluster[WAIT_KEY]))
        if WAIT_KEY in self.provider_config:
            found.append((f"{WAIT_KEY} in provider.libvirt (conf.yml) or "
                          f"providers.libvirt (boxman.yml)",
                          self.provider_config[WAIT_KEY]))
        return found

    @staticmethod
    def _is_running(virsh, vm_name: str) -> bool:
        """
        Whether *vm_name* is running, asked by name: ``domstate`` prints a
        translated state name, domain names are not translated (see
        ``SnapshotManager._pause_for_backup``).
        """
        listed = virsh.execute("list", "--state-running", "--name", warn=True)
        return listed.ok and vm_name in listed.stdout.split('\n')

    def eject_cdrom(self, vm_name: str) -> None:
        """
        Eject cloud-init seed ISO media from a VM's cdrom drive(s).

        Only ejects cdroms whose source file is the seed ISO itself or a
        qcow2 overlay of it (filenames that start with ``seed``).  Other
        cdrom ISOs that may be intentionally mounted are left untouched.

        Called after provisioning completes (once cloud-init has run and the VM
        has an IP address) so the seed ISO is never present during snapshot
        operations.  Uses ``--force`` to bypass the guest kernel's tray lock.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("domblklist", vm_name, "--details", warn=True)
        if not result.ok:
            return
        for row in parse_domblklist(result.stdout):
            if row.device == 'cdrom':
                target = row.target
                source = row.source if row.source is not None else '-'
                if source == '-':
                    self.logger.debug(f"cdrom {target} on {vm_name} is already empty")
                    continue
                basename = os.path.basename(source)
                if not basename.startswith('seed'):
                    self.logger.debug(
                        f"skipping non-seed cdrom {target} on {vm_name} (source: {source})")
                    continue
                self.logger.info(f"ejecting seed cdrom {target} from {vm_name} (was: {source})")
                eject_result = virsh.execute(
                    "change-media", vm_name, target,
                    "--eject", "--force", "--live", "--config",
                    warn=True)
                if not eject_result.ok:
                    self.logger.warning(
                        f"failed to eject cdrom {target} from {vm_name}: "
                        f"{eject_result.stderr.strip()}")

    def eject_install_media(self, vm_name: str, sources,
                            dry_run: bool = False,
                            declared_done: bool = False) -> InstallMediaOutcome:
        """
        Eject a VM's install-only media once its installed system is up.

        See :mod:`~boxman.providers.libvirt.install_media` for when that is.
        The seed eject above runs after every provision; this one runs on
        every ``up`` and ``update`` too, because an install outlasts the
        ``up`` that starts it.

        Args:
            vm_name: the full domain name.
            sources: the media its ``install_only`` cdroms resolve to.
            dry_run: decide, eject nothing.
            declared_done: eject whatever the guest agent says (``boxman
                control finish-install``).
        """
        return eject_finished_install_media(
            VirshCommand(provider_config=self.provider_config), vm_name,
            sources, provider_config=self.provider_config, dry_run=dry_run,
            declared_done=declared_done)

    def get_latest_snapshot(self, vm_name):
        """Return the current snapshot name for a VM, or None if none exists."""
        snapshot_mgr = SnapshotManager(self.provider_config)
        return snapshot_mgr.get_latest_snapshot(vm_name)

    def validate_snapshot(self, vm_name, snapshot_name):
        """
        Validate that a snapshot is intact and can be safely restored.

        Returns:
            tuple[bool, List[str]]: (valid, errors)
        """
        snapshot_mgr = SnapshotManager(self.provider_config)
        return snapshot_mgr.validate_snapshot(vm_name, snapshot_name)

    def snapshot_delete(self, vm_name, snapshot_name):
        """
        Delete a specific snapshot from a VM.

        Args:
            vm_name (str): Name of the VM
            snapshot_name (str): Name of the snapshot to delete

        Its memory image, ``.raw`` and ``.raw.zst``, goes with it, unless
        another snapshot records it (:meth:`memory_images_recorded`).

        Returns:
            bool: True if successful, False otherwise
        """
        self.logger.info(f"deleting the snapshot {snapshot_name} from vm {vm_name}")
        snapshot_mgr = SnapshotManager(self.provider_config)
        return snapshot_mgr.delete_snapshot(
            vm_name, snapshot_name,
            recorded_in_use=self.memory_images_recorded)

    def memory_images_recorded(self) -> FilesInUse | None:
        """
        The memory images every domain's snapshots record, each with the
        ``.raw.zst`` compression leaves beside it
        (:meth:`snapshot_files_in_use`, overlays left out): what a delete or
        a collapse asks once its snapshots are gone, before it removes their
        memory images (#253, #274). ``None`` when that cannot be told.
        """
        return self.snapshot_files_in_use(overlays_too=False)

    # --- what ``snapshot prune`` decides from (#294) ---------------------

    def domains(self) -> list[tuple[str, str]] | None:
        """``(name, uuid)`` of every domain on the connection, as ``virsh
        list --all --uuid --name`` lists them; ``None`` when that cannot be
        read."""
        virsh = VirshCommand(provider_config=self.provider_config)
        listing = virsh.execute("list", "--all", "--uuid", "--name",
                                warn=True)
        return _listed_domains(listing.stdout) if listing.ok else None

    @read_cache.fresh
    def snapshot_references(self) -> References | None:
        """
        G2 of ``snapshot prune``: every file a snapshot of any domain on the
        connection names, mapped to who names it -- ``snapshot 's1' of
        <domain>`` -- by path and by identity, as :meth:`_record_in_use`
        records a file.

        Wider than :meth:`snapshot_files_in_use`, and tolerant of unusual
        snapshots: every ``<source>`` of every ``<disk>`` its XML holds --
        in ``<disks>``, ``<revertDisks>``, the saved ``<domain>`` and
        ``<inactiveDomain>``, and their nested ``<backingStore>`` -- by its
        ``file`` or ``dev``, a volume by the path ``vol-path`` gives it; its
        ``<memory file>``, with the ``.raw.zst`` beside it; and every image
        below each file named (:meth:`_backing_chain_files`), though a file
        confirmed absent has none. What each snapshot records is kept in
        :attr:`References.snapshots`.

        Each domain is read by the UUID the listing gave, not its name
        (:meth:`snapshot_files_in_use`), and one gone meanwhile is skipped
        (:meth:`_raise_if_gone`).

        Fails closed: ``None``, with a warning, when the domains, a domain's
        snapshots, a volume's path or a chain cannot be read, an external
        overlay a snapshot records names no local file, or a file's
        identity cannot be read other than for naming no file.

        The domains are read side by side and taken in listing order, as
        :meth:`disk_paths_in_use` takes them; the chain of a file several
        snapshots name is read once, by the first to need it
        (:class:`.scan_pool.OnceEach`).
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        listing = virsh.execute("list", "--all", "--uuid", "--name",
                                warn=True)
        domains = _listed_domains(listing.stdout) if listing.ok else None
        if domains is None:
            self.logger.warning(
                "could not read the domain list, so what their snapshots "
                "name cannot be told")
            return None
        reads = _ChainReads(self.provider_config)
        chains = OnceEach()

        def read(entry: tuple[str, str]) -> References | None:
            domain, uuid = entry
            snapshots = self._snapshots_named(virsh, domain, uuid)
            if snapshots is None:
                return None
            found = References()
            found.snapshots[domain] = {
                name: record for name, (record, _files) in snapshots.items()}
            for name, (_record, files) in snapshots.items():
                paths = list(files)
                for path in files:
                    chain, why = chains.get(
                        path, lambda path=path: self._chain_or_why(reads, path))
                    if chain is None:
                        self.logger.warning(
                            f"the backing chain of {path}, which snapshot "
                            f"'{name}' of domain {domain} names, could not be "
                            f"read ({why}), so what is built under it cannot "
                            f"be told")
                        return None
                    paths += chain
                if not self._record_named(
                        found, f"snapshot '{name}' of {domain}", paths):
                    return None
            return found

        references = References()
        with InOrder(read, domains, self._scan_workers()) as outcomes:
            for (domain, _uuid), outcome in zip(domains, outcomes,
                                                strict=True):
                try:
                    found = outcome.result()
                except _DomainGoneError:
                    continue
                except _DomainRenamedError as renamed:
                    self.logger.warning(
                        f"domain {domain} was renamed {renamed.name} while its "
                        f"snapshots were read, so what they name was not read "
                        f"-- retry")
                    return None
                if found is None:
                    return None
                references.snapshots.update(found.snapshots)
                _merge_in_use(references, found)
        return references

    def _snapshots_named(self, virsh, domain: str, uuid: str
                         ) -> dict[str, tuple[SnapshotRecord, list[str]]] | None:
        """
        ``{snapshot: (what it records, every file it names)}`` for *domain*,
        whose UUID is *uuid* (:meth:`snapshot_references`), or ``None``, with
        a warning, when that cannot be told.

        Raises:
            _DomainGoneError, _DomainRenamedError: A read failed, and
                *domain* went away or was renamed since.
        """
        where = f"the snapshots of domain {domain}"
        listed = virsh.execute("snapshot-list", uuid, "--name", warn=True)
        if not listed.ok:
            self._raise_if_gone(virsh, domain, uuid)
            self.logger.warning(f"could not list {where}: "
                                f"{(listed.stderr or '').strip()}")
            return None
        names = SnapshotManager._listed_snapshot_names(listed.stdout)
        if any(n == '' for n in names) or len(set(names)) != len(names):
            self.logger.warning(f"could not read {where}: a name is blank or "
                                f"listed twice")
            return None
        found = {}
        for name in names:
            dumped = virsh.execute("snapshot-dumpxml", uuid, name, warn=True)
            if not dumped.ok:
                self._raise_if_gone(virsh, domain, uuid)
                self.logger.warning(
                    f"could not read snapshot '{name}' of domain {domain}: "
                    f"{(dumped.stderr or '').strip()}")
                return None
            try:
                root = ET.fromstring(dumped.stdout)
            except ET.ParseError as exc:
                self.logger.warning(f"could not parse snapshot '{name}' of "
                                    f"domain {domain}: {exc}")
                return None
            named = self._snapshot_files(virsh, root)
            if isinstance(named, str):
                self.logger.warning(f"snapshot '{name}' of domain {domain}: "
                                    f"{named}")
                return None
            found[name] = named
        return found

    @staticmethod
    def _source_path(virsh, source: ET.Element) -> str | None:
        """The local file a disk's ``<source>`` names: its ``file`` or
        ``dev``, or the path of the volume it names (``vol-path``); ``""``
        for one that names nothing local; ``None`` when a volume's path
        cannot be read."""
        path = source.get("file") or source.get("dev")
        if path:
            return path
        volume, pool = source.get("volume"), source.get("pool")
        if not volume:
            return ""
        result = virsh.execute("vol-path", volume, pool=pool, warn=True)
        path = (result.stdout or "").strip() if result.ok else ""
        return path or None

    def _snapshot_files(self, virsh, root: ET.Element
                        ) -> tuple[SnapshotRecord, list[str]] | str:
        """What the snapshot whose XML is *root* records, and every file it
        names (:meth:`snapshot_references`); or why that cannot be told."""
        files: list[str] = []
        for disk in root.iter("disk"):
            for source in disk.iter("source"):
                path = self._source_path(virsh, source)
                if path is None:
                    return (f"the path of volume {source.get('volume')} in "
                            f"pool {source.get('pool')} could not be read")
                if path and path not in files:
                    files.append(path)
        recorded: dict[str, dict[str, str]] = {}
        for section in ("disks", "revertDisks"):
            recorded[section] = {}
            for disk in root.findall(f"{section}/disk"):
                if disk.get("snapshot") != "external":
                    continue
                source = disk.find("source")
                path = (self._source_path(virsh, source)
                        if source is not None else "")
                if not path:
                    return (f"its {section} record an overlay of disk "
                            f"{disk.get('name')} that names no local file")
                recorded[section][disk.get("name", "")] = path
        taken_on = {}
        definition = SnapshotManager._definition_a_revert_builds_on(root)
        for disk in (definition.iter("disk") if definition is not None
                     else ()):
            target, source = disk.find("target"), disk.find("source")
            if target is not None and source is not None and (
                    source.get("file") or source.get("dev")):
                taken_on[target.get("dev", "")] = (source.get("file")
                                                   or source.get("dev"))
        element = root.find("memory")
        memory = element.get("file") if element is not None else None
        if memory:
            files += [memory, f"{memory}.zst"]
        return SnapshotRecord(disks=recorded["disks"],
                              revert_disks=recorded["revertDisks"],
                              taken_on=taken_on, memory=memory), files

    def _chain_or_why(self, reads: _ChainReads, path: str
                      ) -> tuple[list[str] | None, str]:
        """The images below *path*, as :meth:`_backing_chain_files` names
        them; none for a file confirmed absent, a ``.raw.zst`` that is not
        there, or one that is no image; ``None`` when they cannot be read,
        with why, for the warning that names it."""
        if path.endswith(".zst") or self._source_absent(path, sudo=reads.sudo):
            return [], ""
        return self._backing_chain_files(reads, path)

    def _record_named(self, scan: FilesInUse, who: str,
                      paths: list[str]) -> bool:
        """:meth:`_record_in_use` of *paths* as named by *who*; False, with
        a warning, when an identity cannot be read."""
        for path in paths:
            try:
                found = self._identify(path)
            except OSError as exc:
                self.logger.warning(
                    f"could not read the identity of {path}, which {who} "
                    f"names ({exc}): whether a file listed here is that one "
                    f"cannot be told -- make it accessible")
                return False
            if found is None:
                scan.setdefault(os.path.realpath(path), who)
                scan.setdefault(path, who)
                continue
            name, identity = found
            scan.setdefault(name, who)
            scan.setdefault(path, who)
            scan.identities.setdefault(identity, who)
        return True

    @read_cache.fresh
    def files_held(self) -> Held | None:
        """
        G1 of ``snapshot prune``: what every domain uses
        (:meth:`disk_paths_in_use`, its block jobs' destinations included),
        and every CD-ROM and floppy source (:attr:`Held.media`); and also,
        with every image below each, the disks of the definition a managed
        save holds, which the next start runs on (``managedsave-dumpxml``),
        and the scratch and target files of an active backup job
        (``backup-dumpxml``).

        Fails closed: ``None``, with a warning, when any of that cannot be
        read, but for a domain gone meanwhile, a managed save consumed
        meanwhile, and a domain stopped meanwhile, which runs no job.
        """
        media: dict[str, str] = {}
        in_use = self.disk_paths_in_use(media=media)
        if in_use is None:
            return None
        held = Held(in_use)
        held.identities.update(in_use.identities)
        held.media.update(media)
        virsh = VirshCommand(provider_config=self.provider_config)
        reads = _ChainReads(self.provider_config)
        if not self._hold_managed_saves(virsh, reads, held):
            return None
        if not self._hold_backup_jobs(virsh, reads, held):
            return None
        return held

    def _hold_files(self, reads: _ChainReads, held: Held, who: str,
                    paths: list[str]) -> bool:
        """Record *paths* and every image below each as held by *who*;
        False, with a warning, when a chain or an identity cannot be
        read."""
        named = list(paths)
        for path in paths:
            chain, why = self._chain_or_why(reads, path)
            if chain is None:
                self.logger.warning(
                    f"the backing chain of {path}, which {who} holds, could "
                    f"not be read ({why}), so which files it holds cannot be "
                    f"told")
                return False
            named += chain
        return self._record_named(held, who, named)

    def _hold_managed_saves(self, virsh, reads: _ChainReads,
                            held: Held) -> bool:
        """The disks of every managed save's definition, into *held*."""
        flags = ("list", "--all", "--with-managed-save", "--uuid", "--name")
        listing = virsh.execute(*flags, warn=True)
        saved = _listed_domains(listing.stdout) if listing.ok else None
        if saved is None:
            self.logger.warning("could not list the domains holding a "
                                "managed save")
            return False
        for domain, uuid in saved:
            dumped = virsh.execute("managedsave-dumpxml", uuid, warn=True)
            try:
                root = ET.fromstring(dumped.stdout) if dumped.ok else None
            except ET.ParseError:
                root = None
            if root is None:
                again = virsh.execute(*flags, warn=True)
                listed = _listed_domains(again.stdout) if again.ok else None
                if listed is not None and uuid not in {u for _n, u in listed}:
                    continue    # started or undefined meanwhile: no save
                self.logger.warning(
                    f"could not read the managed save of domain {domain}: "
                    f"{(dumped.stderr or '').strip()}")
                return False
            paths = []
            for disk in root.iterfind("./devices/disk"):
                source = disk.find("source")
                path = (self._source_path(virsh, source)
                        if source is not None else "")
                if path is None:
                    self.logger.warning(
                        f"could not read the path of a volume the managed "
                        f"save of domain {domain} names")
                    return False
                if path:
                    paths.append(path)
            if not self._hold_files(reads, held,
                                    f"the managed save of domain {domain}",
                                    paths):
                return False
        return True

    def _hold_backup_jobs(self, virsh, reads: _ChainReads,
                          held: Held) -> bool:
        """The scratch and target files of every active backup job, into
        *held*. ``domjobinfo --rawstats`` says which job a running domain
        runs by its ``operation`` (9, ``VIR_DOMAIN_JOB_OPERATION_BACKUP``);
        a job that does not say is asked for its backup too, and one whose
        backup then cannot be read fails the scan."""
        running = virsh.execute("list", "--uuid", "--name", warn=True)
        active = _listed_domains(running.stdout) if running.ok else None
        if active is None:
            self.logger.warning("could not list the running domains, so "
                                "which backup jobs run cannot be told")
            return False
        for domain, uuid in active:
            # a domain busy with another job can fail to report it ("invalid
            # job statistics type", libvirt 10.10, during a snapshot); its
            # jobs exclude each other, and one that ends shortly is asked
            # again before the scan fails
            for attempt in range(_JOB_ATTEMPTS):
                if attempt:
                    time.sleep(_JOB_RETRY_DELAY)
                info = virsh.execute("domjobinfo", uuid, "--rawstats",
                                     warn=True)
                if info.ok:
                    break
            if not info.ok:
                again = virsh.execute("list", "--uuid", "--name", warn=True)
                listed = _listed_domains(again.stdout) if again.ok else None
                if listed is not None and uuid not in {u for _n, u in listed}:
                    continue    # stopped meanwhile: it runs no job
                self.logger.warning(
                    f"could not read which job domain {domain} runs, so "
                    f"whether a backup job holds files cannot be told: "
                    f"{(info.stderr or '').strip()} -- retry once that job "
                    f"has ended")
                return False
            # "Job type: <n>", a blank line, then one "<field>: <value>"
            # line per typed parameter, none when no job runs (libvirt
            # 10.10); the field names are not translated, the label may be
            _type, _blank, params = (info.stdout or "").partition("\n\n")
            stats = dict(re.findall(r"^\s*([A-Za-z_.]+):\s*(.*?)\s*$",
                                    params, re.M))
            operation = stats.get("operation", "")
            if not stats or (operation and operation != "9"):
                continue
            dumped = virsh.execute("backup-dumpxml", uuid, warn=True)
            try:
                root = ET.fromstring(dumped.stdout) if dumped.ok else None
            except ET.ParseError:
                root = None
            if root is None:
                self.logger.warning(
                    f"domain {domain} runs a job that may be a backup, whose "
                    f"files could not be read: "
                    f"{(dumped.stderr or '').strip()} -- retry once it ends")
                return False
            paths = [element.get("file") or element.get("dev")
                     for disk in root.iterfind("./disks/disk")
                     for element in disk if element.tag in ("scratch",
                                                            "target")]
            if not self._hold_files(reads, held,
                                    f"a backup job of domain {domain}",
                                    [path for path in paths if path]):
                return False
        return True

    def image_headers(self, paths: list[str]) -> dict[str, dict | None]:
        """
        One header level of each of *paths* -- G3 of ``snapshot prune`` --
        as ``{"format": ..., "backing": the image right under it, or
        None}``, or ``None`` for one whose header cannot be read.

        A file this process can read that does not start as a qcow2 image
        is no image built on another, and is not handed to ``qemu-img``.
        Any other is read with ``qemu-img info -U`` (one level, no
        ``--backing-chain``: an overlay whose backing file is gone still
        reads, #289), through the runtime's wrapper; one ``qemu-img``, run
        as the user, may not read is read through libvirt from the pool on
        its directory (:meth:`_libvirt_image`, #221).
        """
        reads = _ChainReads(self.provider_config)
        refreshed: dict[str, bool] = {}
        return {path: self._image_header(reads, path, refreshed)
                for path in paths}

    def _image_header(self, reads: _ChainReads, path: str,
                      refreshed: dict[str, bool]) -> dict | None:
        """:meth:`image_headers` of one file."""
        if is_qcow2_file(path) is False:
            return {"format": "not qcow2", "backing": None}
        qemu_img = f"qemu-img info --output=json -U {shlex.quote(path)}"
        result = reads.cmd.execute_shell(qemu_img, warn=True)
        if not result.ok:
            if (not reads.cmd.sudo_prefix(qemu_img)
                    and self._source_unreadable(reads, path)):
                image = self._libvirt_image(reads, path, refreshed)
                if image is not None:
                    return {"format": image["format"],
                            "backing": image.get("full-backing-filename")}
            return None
        try:
            info = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(info, dict) or not info.get("format"):
            return None
        backing = info.get("full-backing-filename") or info.get(
            "backing-filename")
        if backing and not os.path.isabs(backing):
            backing = os.path.join(os.path.dirname(path), backing)
        return {"format": info["format"], "backing": backing or None}

    def image_locks_held(self, paths: list[str]) -> set[str]:
        """
        The images of *paths* whose lock a process holds: ``qemu-img info``
        without ``-U``, through the runtime's wrapper, refused for a lock.

        Advisory, and the one place the error text is read: a held lock
        keeps a file ``snapshot prune`` would list as removable, and a probe
        that cannot run for any other reason blocks nothing -- G1 has
        already found every file a domain names.
        """
        cmd = LibVirtCommandBase(provider_config=self.provider_config)
        held = set()
        for path in paths:
            result = cmd.execute_shell(
                f"qemu-img info --output=json {shlex.quote(path)}", warn=True)
            if not result.ok and "lock" in (result.stderr or "").lower():
                held.add(path)
        return held

    def memory_image_owner(self, path: str) -> tuple[str, str] | None:
        """
        ``(name, uuid)`` of the domain whose definition the libvirt save
        image *path* holds -- a snapshot's memory image -- or ``None`` when
        that cannot be read.

        A ``.raw`` is read by libvirt (``virsh save-image-dumpxml``), as
        root, though the file is ``0600`` root's. A ``.raw.zst`` is
        decompressed through the runtime's wrapper as far as its header
        (``zstd -dc | head``), and the header parsed
        (:func:`save_image_xml`).
        """
        if path.endswith(".zst"):
            cmd = LibVirtCommandBase(provider_config=self.provider_config)
            # sudo, as the policy says, goes on zstd: the first word
            result = cmd.execute_shell(
                f"zstd -dcq -- {shlex.quote(path)} | head -c "
                f"{SAVE_HEADER_READ} | base64 -w0", warn=True)
            if not result.ok:
                return None
            try:
                data = base64.b64decode((result.stdout or "").strip(),
                                        validate=True)
            except (ValueError, binascii.Error):
                return None
            return save_image_owner(save_image_xml(data))
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute("save-image-dumpxml", path, warn=True)
        return save_image_owner(result.stdout) if result.ok else None

    def disk_snapshot_pool_dirs(self, project: str, cluster: str
                                ) -> list[tuple[str, str]] | None:
        """
        ``(pool, target)`` of each directory pool boxman defined for
        *cluster*'s ``disk_snapshot_dir`` --
        ``bprj__<project>__bprj_<cluster>_disk_snapshots``, or that with
        ``_<n>`` added -- which a ``disk_snapshot_dir`` set otherwise since
        leaves on the old directory (:func:`storage_pools.ensure_pool_on`).
        Only the pools of those names are described; one undefined between
        the listing and its description is passed over.

        Returns ``None`` when the pools cannot be listed, or one of those
        names that is still listed cannot be described.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        named = re.compile(
            re.escape(f"bprj__{project}__bprj_{cluster}_disk_snapshots")
            + r"(?:_[0-9]+)?")
        listing = virsh.execute("pool-list", "--all", "--name", warn=True)
        if not listing.ok:
            return None
        found = []
        for name in (line.strip() for line in listing.stdout.splitlines()):
            if not named.fullmatch(name):
                continue
            dumped = virsh.execute("pool-dumpxml", name, warn=True)
            try:
                root = ET.fromstring(dumped.stdout) if dumped.ok else None
            except ET.ParseError:
                root = None
            if root is None:
                again = virsh.execute("pool-list", "--all", "--name",
                                      warn=True)
                if again.ok and name not in {
                        line.strip() for line in again.stdout.splitlines()}:
                    continue
                return None
            target = root.findtext("./target/path")
            if root.get("type") == "dir" and target:
                found.append((name, target))
        return found

    def collapse_vm(self, full_vm_name: str, workdir: str, vm_info: dict,
                    target: str, no_shutdown: bool, dry_run: bool) -> None:
        """
        ``snapshot collapse`` on one VM, in a process of its own: its
        snapshots newer than *target* merged into its live head
        (:meth:`.storage_workers.StorageWorkers._collapse_one_vm`).

        Raises:
            SnapshotError: as the worker does.
        """
        from .storage_workers import StorageWorkers
        StorageWorkers._collapse_one_vm(
            self.provider_config, full_vm_name, workdir, vm_info, target,
            no_shutdown, dry_run)
    # end snapshots

    @property
    def storage(self) -> StorageManager:
        """A fresh :class:`StorageManager` bound to this session's provider config."""
        return StorageManager(self.provider_config)

    def vm_disk_paths(self, workdir: str, full_vm_name: str,
                      vm_info: dict | None) -> list[str]:
        """*full_vm_name*'s qcow2 files under *workdir*
        (:func:`.storage.vm_disk_paths`)."""
        from .storage import vm_disk_paths
        return vm_disk_paths(workdir, full_vm_name, vm_info)

    def compact_vm(self, full_vm_name: str, workdir: str, vm_info: dict,
                   method: str, drop_snapshots: bool, no_shutdown: bool,
                   dry_run: bool) -> None:
        """
        ``storage compact`` on one VM, in a process of its own
        (:meth:`.storage_workers.StorageWorkers._compact_one_vm`).

        Raises:
            SnapshotError: as the worker does.
        """
        from .storage_workers import StorageWorkers
        StorageWorkers._compact_one_vm(
            self.provider_config, full_vm_name, workdir, vm_info, method,
            drop_snapshots, no_shutdown, dry_run)

    ### control vm
    def suspend_vm(self, vm_name: str) -> bool:
        """
        Suspend (pause) a VM.

        Args:
            vm_name: Name of the VM to suspend

        Returns:
            True if successful, False otherwise
        """
        try:
            virsh = VirshCommand(provider_config=self.provider_config)

            # check if the vm is running
            result = virsh.execute("domstate", vm_name, warn=True)
            if not result.ok or "running" not in result.stdout:
                self.logger.warning(f"vm {vm_name} is not running, cannot suspend")
                return False

            # try to suspend the vm
            self.logger.info(f"suspending the vm {vm_name}")
            result = virsh.execute("suspend", vm_name)

            if not result.ok:
                self.logger.error(f"failed to suspend the vm {vm_name}: {result.stderr}")
                return False

            # verify if the vm is suspended
            verify_result = virsh.execute("domstate", vm_name)
            if "paused" in verify_result.stdout:
                self.logger.info(f"suspended the vm {vm_name} successfully")
                return True
            else:
                self.logger.error(
                    f"vm {vm_name} not suspended. current state: {verify_result.stdout}")
                return False

        except Exception as exc:
            self.logger.error(f"error suspending the vm {vm_name}: {exc}")
            return False

    def resume_vm(self, vm_name: str) -> bool:
        """
        Resume a suspended VM.

        Args:
            vm_name: Name of the VM to resume

        Returns:
            True if successful, False otherwise
        """
        try:
            virsh = VirshCommand(provider_config=self.provider_config)

            # check if the vm is suspended
            result = virsh.execute("domstate", vm_name, warn=True)
            if not result.ok:
                self.logger.warning(f"vm {vm_name} does not exist")
                return False
            if "paused" not in result.stdout:
                self.logger.warning(
                    f"vm {vm_name} is not suspended (current state: {result.stdout.strip()})")
                return False

            # try to resume the vm
            self.logger.info(f"resuming the vm {vm_name}")
            result = virsh.execute("resume", vm_name)

            if not result.ok:
                self.logger.error(f"failed to resume the vm {vm_name}: {result.stderr}")
                return False

            # verify that the vm is running
            verify_result = virsh.execute("domstate", vm_name)
            if "running" in verify_result.stdout:
                self.logger.info(f"the vm {vm_name} resumed successfully")
                # its clock stood still while it was paused (#275)
                self._set_guest_clock(virsh, vm_name,
                                      came_back_from="a pause")
                return True
            else:
                self.logger.error(
                    f"the vm {vm_name} not resumed. current state: {verify_result.stdout}")
                return False

        except Exception as exc:
            self.logger.error(f"error resuming the vm {vm_name}: {exc}")
            return False

    def has_managed_save(self, vm_name: str) -> bool | None:
        """
        Whether *vm_name* holds managed saved state.

        Returns ``None`` when the question could not be answered. That is
        deliberately not ``False``: "no managed save" authorises a cold boot,
        and an unanswered probe must never authorise one (#164 FB-3).
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        result = virsh.execute(
            "list", "--all", "--with-managed-save", "--name",
            hide=True, warn=True)
        if not result.ok:
            self.logger.error(
                f"could not determine whether {vm_name} holds managed saved "
                f"state: {(result.stderr or '').strip()}")
            return None
        names = {
            line.strip() for line in result.stdout.splitlines() if line.strip()
        }
        return vm_name in names

    def _quarantine_save_file(self, save_path: str) -> str | None:
        """
        Move an external save image aside before it is applied.

        Returns the new path, or ``None`` if it could not be moved — in which
        case the restore must not go ahead. Applying an image that cannot
        first be taken out of the restore path risks leaving it there for a
        second, corrupting restore (#164 FB-3).
        """
        quarantined = f"{save_path}.restoring-{int(time.time())}"
        try:
            os.rename(save_path, quarantined)
            return quarantined
        except OSError as exc:
            self.logger.error(
                f"refusing to restore from {save_path}: it could not be moved "
                f"aside first ({exc}). Applying it where it lies risks leaving "
                f"it behind for a second restore, against disks the guest "
                f"would have written to by then.")
            return None

    def _discard_quarantined_save(self, quarantined: str) -> None:
        """
        Remove an image libvirt has now consumed.

        A failure here is a warning, not an error: the file is already out of
        the path :meth:`restore_vm` looks at, so it cannot be replayed. Only
        the disk space is at stake.
        """
        try:
            os.remove(quarantined)
        except OSError as exc:
            self.logger.warning(
                f"could not remove the consumed save image {quarantined}: "
                f"{exc}. It is out of the restore path and cannot be applied "
                f"again; remove it by hand to reclaim the space.")

    #: where libvirt's system instance keeps managed save images
    _MANAGED_SAVE_DIR = "/var/lib/libvirt/qemu/save"

    def _managed_save_time(self, virsh, vm_name: str) -> float | None:
        """
        When *vm_name*'s managed save was written, in Unix epoch seconds:
        its image's mtime, read before the start that consumes it, for the
        warning when its clock cannot be set (#275).

        None when that cannot be read: under any URI but
        ``qemu:///system``, whose images alone are kept where this looks,
        or when ``stat`` fails there. Its directories are installed 0751,
        searchable by anyone, so the ``stat`` needs no root even under
        ``use_sudo: false``.
        """
        if self.provider_config.get('uri', 'qemu:///system') != 'qemu:///system':
            return None
        path = f"{self._MANAGED_SAVE_DIR}/{vm_name}.save"
        try:
            result = virsh.execute_shell(f"stat -c %Y {shlex.quote(path)}",
                                         warn=True)
        except Exception:
            return None
        stamp = str(result.stdout).strip() if result.ok else ''
        return float(stamp) if stamp.isdigit() else None

    def _confirm_running(self, virsh, vm_name: str) -> bool:
        """Confirm *vm_name* actually reached the running state."""
        verify = virsh.execute("domstate", vm_name, warn=True)
        if verify.ok and "running" in verify.stdout:
            # what a restore did: printed by default, hidden by -q
            self.logger.status(f"vm {vm_name} is running")
            return True
        self.logger.error(
            f"vm {vm_name} did not reach the running state "
            f"(state: {(verify.stdout or '').strip() or 'unknown'})")
        return False

    def save_vm(self, vm_name: str, workdir: str) -> bool:
        """
        Save the guest's memory to disk so that ``up`` can bring it back.

        Uses ``virsh managedsave`` rather than an external ``virsh save``:
        libvirt then owns the memory image and restores it on the next
        ``start``. The external form left the domain plain 'shut off' with
        no record that a save existed, so ``up`` cold-booted it and the
        image was never read again (#164 FB-3).

        *workdir* is accepted for signature compatibility and is deliberately
        unused — libvirt chooses the location (``/var/lib/libvirt/qemu/save``,
        which the docker runtime persists as of #164 FB-2).

        A paused guest is saved too, and comes back running: its vCPUs are
        stopped but its memory is there to write out (#276).

        Args:
            vm_name: Name of the VM to save
            workdir: Ignored; libvirt owns the memory image's location

        Returns:
            True if successful, False otherwise
        """
        try:
            virsh = VirshCommand(provider_config=self.provider_config)

            result = virsh.execute("domstate", vm_name, warn=True)
            if not result.ok:
                self.logger.error(
                    f"could not read the state of vm {vm_name}: "
                    f"{(result.stderr or '').strip()}")
                return False
            state = (result.stdout or '').strip()
            if "running" not in state and "paused" not in state:
                # Shut off holds no memory to write; shut off with a managed
                # save already holds the image this would write.
                held = (self.has_managed_save(vm_name)
                        if state in ('shut off', 'shutoff') else None)
                self.logger.warning(
                    f"vm {vm_name} already holds a managed save, nothing "
                    f"more to save" if held else
                    f"vm {vm_name} is {state or 'in an unknown state'}, "
                    f"not running or paused: there is no state to save")
                return False

            self.logger.info(f"saving the vm {vm_name} state (managed save)")
            # --running: the next start runs the guest whatever state it was
            # saved from. libvirt otherwise records the state, so a guest
            # saved while paused would come back paused, which restore_vm
            # and start_vm both read as a start that failed — and `up`
            # resumes a paused VM anyway (#276).
            result = virsh.execute(
                "managedsave", vm_name, "--running", warn=True)
            if not result.ok:
                # A guest libvirt cannot save — one with PCI passthrough, for
                # instance — is reported as a failure. Quietly shutting it
                # down or destroying it instead would be exactly the silent
                # substitution this fix exists to remove (#164 FB-3).
                self.logger.error(
                    f"failed to save the vm {vm_name} state: "
                    f"{(result.stderr or '').strip()}")
                return False

            # Verify both halves. Either can hold while the save is useless:
            # a stopped guest with no image, or an image whose guest kept
            # running.
            state = virsh.execute("domstate", vm_name, warn=True)
            if not state.ok or "shut off" not in state.stdout:
                self.logger.error(
                    f"vm {vm_name} did not stop after managedsave "
                    f"(state: {(state.stdout or '').strip() or 'unknown'})")
                return False

            saved = self.has_managed_save(vm_name)
            if saved is not True:
                self.logger.error(
                    f"vm {vm_name} reports no managed saved state after "
                    f"managedsave reported success"
                    if saved is False else
                    f"could not confirm managed saved state for vm {vm_name}")
                return False

            self.logger.info(f"vm {vm_name} state saved successfully")
            return True

        except Exception as exc:
            self.logger.error(f"error saving the vm {vm_name} state: {exc}")
            return False

    def restore_vm(self, vm_name: str, workdir: str,
                   allow_legacy: bool = False) -> bool:
        """
        Bring a saved guest back.

        Managed saved state is restored by ``virsh start``; libvirt reads the
        memory image and removes it itself.

        An *external* ``<workdir>/<vm>.save`` written by an older boxman is
        honoured only when *allow_legacy* is set — that is, when the user
        asked for it with ``boxman control start --restore``. Ordinary ``up``
        refuses: nothing binds such a file to the disk's current contents, so
        restoring one that has gone stale corrupts the guest. Silent state
        loss is bad; silent state *corruption* is worse (#164 FB-3).

        Args:
            vm_name: Name of the VM to restore
            workdir: Directory an older boxman may have written a save into
            allow_legacy: Honour an external save file rather than refusing

        Returns:
            True if successful, False otherwise
        """
        try:
            virsh = VirshCommand(provider_config=self.provider_config)

            saved = self.has_managed_save(vm_name)
            if saved is None:
                # Never fall through to a legacy restore on a failed probe:
                # the domain may well hold managed saved state that the
                # external file would then be applied on top of.
                self.logger.error(
                    f"could not determine whether vm {vm_name} holds managed "
                    f"saved state; refusing to guess")
                return False

            if saved:
                saved_at = self._managed_save_time(virsh, vm_name)
                self.logger.info(
                    f"restoring the vm {vm_name} from managed save")
                result = virsh.execute("start", vm_name, warn=True)
                if not result.ok:
                    self.logger.error(
                        f"failed to restore the vm {vm_name}: "
                        f"{(result.stderr or '').strip()}")
                    return False
                if not self._confirm_running(virsh, vm_name):
                    return False
                self._set_guest_clock(virsh, vm_name, stopped_at=saved_at,
                                      came_back_from="its managed save")
                return True

            save_path = os.path.join(
                os.path.expanduser(workdir), f"{vm_name}.save")
            if not os.path.exists(save_path):
                self.logger.error(
                    f"vm {vm_name} holds no managed saved state and there is "
                    f"no save file at {save_path}")
                return False

            if not allow_legacy:
                self.logger.error(
                    f"vm {vm_name} has an external save file at {save_path}, "
                    f"left by an older boxman. Restoring it automatically is "
                    f"not safe: nothing ties it to the current contents of "
                    f"the disk. Run 'boxman control start --restore' to use "
                    f"it deliberately, or delete it to cold-boot.")
                return False

            state = virsh.execute("domstate", vm_name, warn=True)
            if not state.ok:
                self.logger.error(
                    f"could not read the state of vm {vm_name}: "
                    f"{(state.stderr or '').strip()}")
                return False
            if "running" in state.stdout:
                # This used to shut a running guest down in order to apply a
                # possibly stale external save. Refuse instead (#164 FB-3).
                self.logger.error(
                    f"vm {vm_name} is running; refusing to stop it to apply "
                    f"the external save file at {save_path}")
                return False

            # Move the image out of the restore path *before* applying it.
            # Deleting it afterwards is not enough: if that removal fails the
            # file is still sitting at its usual name, and the next
            # `control start --restore` replays it against disks the guest
            # has written to in the meantime. Consumption has to be recorded
            # durably, and the only durable record available here is the
            # file's absence from the path the restore looks at (#164 FB-3).
            try:
                saved_at = os.path.getmtime(save_path)
            except OSError:
                saved_at = None
            consuming_path = self._quarantine_save_file(save_path)
            if consuming_path is None:
                return False

            self.logger.info(f"restoring the vm {vm_name} from {save_path}")
            result = virsh.execute("restore", consuming_path, warn=True)
            if not result.ok:
                # The image stays quarantined. A failed restore does not
                # prove it was never applied: libvirt resumes the guest's
                # CPUs before it finishes writing runtime status, and stops
                # the guest again if that write fails — by which point the
                # disks may already have changed. Putting the image back
                # under its replayable name would offer it to the next
                # restore as if nothing had happened (#164 FB-3).
                self.logger.error(
                    f"failed to restore the vm {vm_name}: "
                    f"{(result.stderr or '').strip()}\n"
                    f"The memory image is kept aside at {consuming_path} "
                    f"rather than returned to {save_path}: a failed restore "
                    f"cannot establish that the guest never ran, so applying "
                    f"it again may not be safe. Inspect it there, and move it "
                    f"back yourself only if you are sure.")
                return False

            self._discard_quarantined_save(consuming_path)
            if not self._confirm_running(virsh, vm_name):
                return False
            self._set_guest_clock(virsh, vm_name, stopped_at=saved_at,
                                  came_back_from=f"the save file {save_path}")
            return True

        except Exception as exc:
            self.logger.error(f"error restoring the vm {vm_name}: {exc}")
            return False
    ### end control vm

    def configure_vm_cpu_memory(self,
                                vm_name: str,
                                cpus: dict[str, int] | None = None,
                                memory_mb: int | None = None,
                                max_vcpus: int | None = None,
                                max_memory_mb: int | None = None) -> bool:
        """
        Configure cpu and memory settings for a vm.

        Args:
            vm_name: Name of the vm
            cpus: Dictionary with 'sockets', 'cores', 'threads' keys
            memory_mb: Memory in MB
            max_vcpus: Maximum vCPU ceiling for hot-scaling
            max_memory_mb: Maximum memory ceiling in MB for hot-scaling

        Returns:
            True if successful, False otherwise
        """
        editor = VirshEdit(provider_config=self.provider_config)
        return editor.configure_cpu_memory(
            vm_name, cpus, memory_mb,
            max_vcpus=max_vcpus, max_memory_mb=max_memory_mb)

    def configure_vm_memballoon(self,
                                vm_name: str,
                                memballoon: dict[str, Any] | None) -> bool:
        """
        Configure the virtio-balloon device for a vm.

        Args:
            vm_name: Name of the vm
            memballoon: memballoon configuration dict
                (``free_page_reporting``, ``autodeflate``, ``stats_period``)
                or None to skip

        Returns:
            True if successful (or nothing to do), False otherwise
        """
        editor = VirshEdit(provider_config=self.provider_config)
        return editor.configure_memballoon(vm_name, memballoon)

    ### update operations (for `boxman update`)

    def shutdown_and_wait(self, vm_name: str, timeout: int = 60,
                          force_after: bool = True) -> bool:
        """
        Gracefully shut down a VM and wait until it reaches 'shut off' state.

        Args:
            vm_name: Name of the VM
            timeout: Maximum seconds to wait for graceful shutdown
            force_after: fall back to ``virsh destroy`` on timeout. The
                default preserves the restart behaviour. Callers that are
                about to *change* the domain pass False: a forced stop is
                a guest that did not shut down cleanly, and it must not
                come back as a success that then authorises a detach
                (#164 F2 review, amendment 1).

        Returns:
            True if the VM shut off, False otherwise
        """
        virsh = VirshCommand(provider_config=self.provider_config)

        # check current state
        result = virsh.execute('domstate', vm_name, warn=True)
        if result.ok and 'shut off' in result.stdout:
            return True

        # attempt graceful shutdown
        self.logger.info(f"shutting down VM {vm_name}...")
        virsh.execute('shutdown', vm_name, warn=True)

        return shutdown_and_wait(virsh, vm_name, timeout=timeout,
                                 force_after=force_after,
                                 logger=self.logger)

    def update_vm(self, vm_name: str, full_vm_name: str,
                  vm_info: dict[str, Any], workdir: str,
                  finish_install: str, result_queue,
                  dry_run: bool = False, allow_restart: bool = False,
                  force_restart: bool = False,
                  install_done: bool = False) -> None:
        """
        Diff the domain *full_vm_name* against *vm_info*, its declaration,
        and apply what changed (:func:`.vm_update.update_vm`): its result
        goes on *result_queue* as ``(vm_name, {'status': ..., 'details':
        ...})``. *finish_install* is the command that declares its install
        done, for the message that names it.
        """
        from .vm_update import update_vm
        update_vm(self, vm_name, full_vm_name, vm_info, workdir,
                  finish_install, result_queue, dry_run=dry_run,
                  allow_restart=allow_restart, force_restart=force_restart,
                  install_done=install_done)

    def update_vm_cpu_memory(self,
                             vm_name: str,
                             cpus: dict[str, int] | None,
                             memory_mb: int | None,
                             vm_state: str,
                             actual_cpus: dict[str, int],
                             actual_memory_mb: int,
                             max_vcpus: int | None = None,
                             max_memory_mb: int | None = None) -> dict[str, Any]:
        """
        Apply CPU and/or memory changes, choosing hot or cold path.

        Args:
            vm_name: Full VM domain name
            cpus: Desired CPU topology (sockets, cores, threads) or None
            memory_mb: Desired memory in MiB or None
            vm_state: Current VM state string
            actual_cpus: Current CPU topology dict
            actual_memory_mb: Current memory in MiB
            max_vcpus: Desired max vCPU ceiling or None
            max_memory_mb: Desired max memory ceiling in MiB or None

        Returns:
            Dict with 'success', 'method' ('hot'/'cold'), 'restart_needed' keys
        """
        editor = VirshEdit(provider_config=self.provider_config)
        from .vm_differ import VMStateDiffer
        is_running = vm_state == 'running'
        is_active = VMStateDiffer.domain_is_active(vm_state)

        if not is_active:
            # Genuinely down: a cold XML redefine is the whole change, and
            # the next boot uses it. Nothing is pending.
            success = editor.configure_cpu_memory(
                vm_name, cpus, memory_mb,
                max_vcpus=max_vcpus, max_memory_mb=max_memory_mb)
            return {'success': success, 'method': 'cold', 'restart_needed': False}

        if not is_running:
            # Active but not running -- a paused guest. The redefine reaches
            # the persistent config only; the live domain keeps the old
            # values and cannot be hot-plugged in this state. Every
            # non-running state used to take the branch above and report
            # restart_needed=False, so the worker announced a change that
            # was not in effect (#164 C1 review, finding 6).
            success = editor.configure_cpu_memory(
                vm_name, cpus, memory_mb,
                max_vcpus=max_vcpus, max_memory_mb=max_memory_mb)
            pending = self._live_config_differs(
                vm_name, cpus, memory_mb, actual_cpus, actual_memory_mb,
                max_vcpus, max_memory_mb)
            if pending:
                self.logger.info(
                    f"VM {vm_name}: persistent config updated. The guest is "
                    f"paused, so a restart is needed for it to take effect.")
            return {'success': success, 'method': 'cold',
                    'restart_needed': pending}

        # VM is running — update persistent config and apply live where
        # possible. Libvirt does NOT allow raising the live maximum vCPU
        # or memory ceiling on a running VM, so increases beyond the
        # current max require a restart.
        #
        # Strategy:
        # 1. Update the persistent (inactive) config in ONE shot via
        #    virsh dumpxml --inactive + modify + virsh define.
        # 2. For changes within the current live ceiling: hot-set live.
        # 3. For changes exceeding the ceiling: flag restart_needed.

        # --- Step 1: update persistent config (inactive XML) ---
        xml_content = editor.get_domain_xml(vm_name, inactive=True)

        desired_total = None
        if cpus:
            desired_total = (cpus.get('sockets', 1)
                             * cpus.get('cores', 1)
                             * cpus.get('threads', 1))

        # memory mods only apply when the memory actually changes (or a
        # new ceiling is requested); the clamping/scaling algorithm itself
        # is shared with VirshEdit.configure_cpu_memory
        memory_for_mods = (
            memory_mb
            if memory_mb is not None
            and (memory_mb != actual_memory_mb or max_memory_mb is not None)
            else None)

        modifications, remove_topology = editor.cpu_memory_modifications(
            cpus, memory_for_mods, max_vcpus, max_memory_mb,
            logger=self.logger)

        if remove_topology:
            xml_content = editor._drop_topology(xml_content)

        if modifications:
            modified_xml = editor.modify_xml_xpath(xml_content, modifications)
            if not editor.redefine_domain(vm_name, modified_xml):
                self.logger.error(
                    f"VM {vm_name}: failed to update persistent config")
                return {'success': False, 'method': 'hot', 'restart_needed': False}

        # --- Step 2 & 3: live changes ---
        restart_needed = False
        success = True

        if cpus and desired_total:
            current_max = actual_cpus.get('total_vcpus', 1)
            if desired_total <= current_max:
                if not editor.hot_set_vcpus(vm_name, desired_total):
                    # hot-unplug may not be supported; fall back to restart
                    self.logger.info(
                        f"VM {vm_name}: live vCPU change failed, "
                        f"will restart to apply")
                    restart_needed = True
            else:
                # live max can't be raised on a running VM
                restart_needed = True

        differ = None

        def _live_max_memory_mb() -> int:
            nonlocal differ
            if differ is None:
                from .vm_differ import VMStateDiffer
                differ = VMStateDiffer(provider_config=self.provider_config)
            return differ.get_max_memory_mb(vm_name)

        if memory_mb is not None and memory_mb != actual_memory_mb:
            current_max_mem = _live_max_memory_mb()

            if memory_mb <= current_max_mem:
                if not editor.hot_set_memory(vm_name, memory_mb):
                    # hot memory change failed; fall back to restart
                    self.logger.info(
                        f"VM {vm_name}: live memory change failed, "
                        f"will restart to apply")
                    restart_needed = True
            else:
                # live max can't be raised on a running VM
                restart_needed = True

        # The two blocks above only run when the current cpu count or memory
        # size changed. A change to the *ceilings* alone leaves both `cpus`
        # and `memory_mb` None, so nothing set restart_needed -- while the
        # persistent config had already been rewritten above and libvirt
        # cannot raise a live ceiling. `update` reported a plain "updated"
        # and the guest kept the old ceiling (#164 C1).
        #
        # So decide from what is still different between the live domain and
        # what was asked for, rather than from which branch happened to run.
        if max_vcpus is not None and max_vcpus != actual_cpus.get('total_vcpus'):
            restart_needed = True
        if max_memory_mb is not None and max_memory_mb != _live_max_memory_mb():
            restart_needed = True

        if restart_needed:
            self.logger.info(
                f"VM {vm_name}: persistent config updated. "
                f"Restart needed for changes to take effect "
                f"(live max ceiling cannot be raised on a running VM).")

        method = 'cold' if restart_needed else 'hot'
        return {'success': success, 'method': method, 'restart_needed': restart_needed}

    def shared_folders_pending(self, vm_name: str,
                               desired_folders: list[dict[str, Any]] | None,
                               vm_active: bool) -> bool:
        """
        Do any shared folders still differ between live and desired?

        Asked **after** the changes are applied. The differ computes the
        same thing before them, and propagating that answer meant a
        successful live attachment still reported a pending restart -- and
        with --restart, power-cycled the guest for nothing (#164 C1 review
        round 2, finding 5).
        """
        if not vm_active:
            # nothing is running, so nothing is waiting for a boot
            return False
        import os as _os

        manager = SharedFolderManager(
            vm_name=vm_name, provider_config=self.provider_config)
        live = {f['name']: f for f in manager.get_attached_shared_folders()}

        def _norm(folder):
            return (
                _os.path.abspath(
                    _os.path.expanduser(folder.get('host_path', ''))),
                bool(folder.get('readonly', False)),
            )

        desired_names = set()
        for folder in (desired_folders or []):
            name = folder.get('name', '')
            desired_names.add(name)
            attached = live.get(name)
            if attached is None or _norm(attached) != _norm(folder):
                return True
        return any(name not in desired_names for name in live)

    def cdroms_pending(self, vm_name: str) -> bool:
        """
        Does a CDROM drive still differ between the live and the persistent
        definition of the active *vm_name*?

        Asked **after** the changes are applied, as
        :meth:`shared_folders_pending` is and for the same reason: the
        differ's answer describes the state before them. On an active
        domain a CDROM is added or removed in the persistent definition
        alone (#222), so this is what says the guest is owed a restart --
        and that it no longer is, once a pending drive has been dropped
        from the config again.
        """
        manager = CDROMManager(vm_name=vm_name, provider_config=self.provider_config)
        return bool(cdroms_awaiting_boot(
            manager.get_attached_cdroms(),
            manager.get_attached_cdroms(inactive=True)))

    def persistent_disks(self, vm_name: str) -> list[dict[str, Any]]:
        """
        The domain's disks as its **persistent** definition has them.

        `detach-disk --config` edits that definition, so it is the one a
        removal has to be decided and verified against. Reading the live
        domain instead meant a record for the disk running at vdb could
        authorise detaching a different disk configured at vdb -- no race
        needed, an earlier config-only replacement suffices (#164 F2
        review, finding 3).
        """
        from .vm_differ import VMStateDiffer
        differ = VMStateDiffer(provider_config=self.provider_config)
        return differ.get_actual_disks(vm_name, inactive=True)

    def remove_vm_disks(self, vm_name: str,
                        records: list[Any]) -> dict[str, Any]:
        """
        Detach *records* from an inactive *vm_name*, re-verifying each.

        Every check is repeated **immediately before each detach**, not once
        for the batch. Detaching vdb and vdc in one call: if vdc's
        attachment changes after vdb comes off -- or the guest is started
        between the two -- a snapshot taken before the loop would authorise
        the second detach against state that no longer holds (#164 F2
        review round 2, finding 1).

        Never deletes an image. Never touches a record it did not detach.

        Returns:
            ``{'detached': [names], 'deferred': reason or None}``. A
            deferral is an ordinary outcome the caller reports as pending;
            it is not a failure.

        Raises:
            ProvisionError: if the domain is active, a probe cannot be
                answered, or a detach fails. Ownership records survive
                every one of those.
        """
        from .vm_differ import VMStateDiffer

        differ = VMStateDiffer(provider_config=self.provider_config)
        virsh = VirshCommand(provider_config=self.provider_config)
        detached: list[str] = []

        for record in records:
            # --- re-checked for this record, not for the batch ---
            state = differ.get_vm_state(vm_name)
            if VMStateDiffer.domain_is_active(state):
                raise ProvisionError(
                    f"refusing to detach {record.target} from {vm_name}: it "
                    f"is {state}, not inactive")

            saved = self.has_managed_save(vm_name)
            if saved is None:
                # The probe failed. An unanswered question never authorises
                # a change, and it must not read as an ordinary deferral --
                # a pending status does not fail the command, so automation
                # would never see it (#164 F2 review, amendment 2).
                raise ProvisionError(
                    f"refusing to detach disks from {vm_name}: could not "
                    f"determine whether it holds managed saved state")
            if saved:
                # The next start restores saved state, which carries its own
                # domain XML -- editing the persistent definition would not
                # give the resumed guest the new layout. Expected, and
                # reported as pending rather than as a failure.
                return {
                    'detached': detached,
                    'deferred': (
                        f"{vm_name} holds managed saved state, so a detach "
                        f"would not reach the guest it resumes; start it and "
                        f"shut it down, then update again"),
                }

            by_target = {d['target']: d for d in self.persistent_disks(vm_name)}
            attached = by_target.get(record.target)
            if attached is None:
                self.logger.info(
                    f"VM {vm_name}: {record.target} is already absent from the "
                    f"persistent definition; dropping its ownership record")
                forget_disk(virsh, vm_name, record.name)
                continue
            if attached.get('source') != record.source:
                raise ProvisionError(
                    f"refusing to detach {record.target} from {vm_name}: its "
                    f"persistent definition now has "
                    f"{attached.get('source')!r}, not the {record.source!r} "
                    f"boxman attached")
            detach_disk(virsh, vm_name, record.target)
            forget_disk(virsh, vm_name, record.name)
            detached.append(record.name)

        return {'detached': detached, 'deferred': None}

    def virsh_invocation(self, *args: Any, **kwargs: Any) -> str:
        """
        A complete virsh command an operator can copy, for this session.

        Takes the arguments rather than returning a prefix: under a
        container runtime the wrapper quotes the command, so arguments
        appended afterwards would land *outside* the quotes and the
        suggestion would not run (#164 F2 review round 2, finding 9).

        A bare ``virsh …`` also reaches the default connection, which is
        the same defect as issuing one -- it would act on a different host,
        or fail, depending on the operator's environment (findings 2, 10).
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        built = virsh.shown(*args, **kwargs)
        # shown() alone omits the runtime wrapper, which is applied
        # separately at execution time -- so under the docker-compose
        # runtime the advice named host libvirt instead of the container
        # (#164 F2 review round 2, finding 9).
        try:
            built = virsh._wrap_for_runtime(built)
        except ConfigError:
            # Generating a suggestion must never abort the run; an
            # unwrappable runtime is a misconfiguration that surfaces on
            # the next real command anyway.
            self.logger.debug(
                "could not wrap the suggested virsh invocation for the "
                "runtime; reporting it unwrapped")
        return built.rstrip()

    def _live_config_differs(self, vm_name, cpus, memory_mb, actual_cpus,
                             actual_memory_mb, max_vcpus, max_memory_mb) -> bool:
        """Does the live domain still differ from what was asked for?

        Asked of the live state rather than of which code branch ran --
        which is what made a ceiling-only change report nothing pending
        (#164 C1).
        """
        if cpus:
            desired_total = (cpus.get('sockets', 1) * cpus.get('cores', 1)
                             * cpus.get('threads', 1))
            if desired_total != actual_cpus.get('current_vcpus',
                                                actual_cpus.get('total_vcpus')):
                return True
            # ...and the shape, not only the count. Two sockets of one core
            # to one socket of two cores keeps the count: diff_vm() sees the
            # change and the persistent XML is rewritten, but comparing
            # totals alone reported nothing pending and the worker called it
            # updated (#164 C1 review round 2, finding 6).
            #
            # Defaulted the way the differ and the XML writer default them:
            # an omitted `cores` means 1 to both, and skipping the keys that
            # were merely left out let `{sockets: 1}` against a 1x2x1 guest
            # report nothing pending (#164 C1 review round 3, finding 5).
            for key in ('sockets', 'cores', 'threads'):
                actual_value = actual_cpus.get(key)
                if actual_value is not None and cpus.get(key, 1) != actual_value:
                    return True
        if memory_mb is not None and memory_mb != actual_memory_mb:
            return True
        if max_vcpus is not None and max_vcpus != actual_cpus.get('total_vcpus'):
            return True
        if max_memory_mb is not None:
            from .vm_differ import VMStateDiffer
            differ = VMStateDiffer(provider_config=self.provider_config)
            if max_memory_mb != differ.get_max_memory_mb(vm_name):
                return True
        return False

    def update_vm_disks(self,
                        vm_name: str,
                        new_disks: list[dict[str, Any]],
                        resize_disks: list[dict[str, Any]],
                        workdir: str,
                        disk_prefix: str,
                        vm_running: bool,
                        removed_disks: list[Any] | None = None) -> bool:
        """
        Apply disk changes: create+attach new disks and resize existing ones.

        Args:
            vm_name: Full VM domain name
            new_disks: List of disk configs to create and attach
            resize_disks: List of dicts with target, source, desired_size_mb
            workdir: Working directory for disk images
            disk_prefix: Prefix for disk image filenames
            vm_running: Whether the VM is currently running
            removed_disks: DiskRecords cleared for detaching by
                :func:`plan_disk_removals`. The caller decides *whether*
                a detach is allowed to happen now; this applies the ones
                it is handed.

        Returns:
            True if all operations succeeded, False otherwise
        """
        success = True
        disk_manager = DiskManager(vm_name=vm_name, provider_config=self.provider_config)

        # create and attach new disks
        for disk_config in new_disks:
            self.logger.info(
                f"adding new disk '{disk_config.get('name', 'disk')}' "
                f"to VM {vm_name}")
            if not disk_manager.configure_from_disk_config(
                disk_config=disk_config,
                workdir=workdir,
                disk_prefix=disk_prefix
            ):
                self.logger.error(
                    f"failed to add disk '{disk_config.get('name')}' to {vm_name}")
                success = False

        # resize existing disks
        for resize_info in resize_disks:
            self.logger.info(
                f"resizing disk {resize_info['target']} on {vm_name} from "
                f"{resize_info['current_size_mb']}M to {resize_info['desired_size_mb']}M")
            if not disk_manager.resize_disk(
                disk_path=resize_info['source'],
                target_dev=resize_info['target'],
                new_size_mb=resize_info['desired_size_mb'],
                vm_running=vm_running
            ):
                self.logger.error(
                    f"failed to resize disk {resize_info['target']} on {vm_name}")
                success = False

        return success
