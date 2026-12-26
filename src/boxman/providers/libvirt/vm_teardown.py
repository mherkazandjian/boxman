"""
Tearing one VM down (:class:`VMTeardown`): its storage inventoried while the
domain exists, the domain undefined, and what it owned removed once it is
confirmed gone, through
:func:`~boxman.providers.libvirt.disk_cleanup.remove_vm_storage`; and the
locator a teardown that kept a file left, retired once the inventory it names
is gone (:func:`retire_stale_teardown_locator`).
"""

import contextlib
import dataclasses
import os

from boxman.config_cache import teardown_locator_dir
from boxman.exceptions import ProvisionError
from boxman.providers.libvirt.disk_cleanup import (
    RECORDS_NONE,
    RECORDS_PRESENT,
    RECORDS_UNKNOWN,
    RECORDS_UNREADABLE,
    StorageInventory,
    boot_family_candidates,
    load_teardown_inventory,
    memory_image_candidates,
    memory_image_name,
    read_teardown_locator,
    remove_vm_storage,
    save_teardown_inventory,
    save_teardown_locator,
    snapshot_only_overlays,
    teardown_inventory_path,
    teardown_locator_path,
)
from boxman.providers.libvirt.virsh_parse import LOCAL_SOURCE_TYPES
from boxman.utils.fs_safety import entry_exists, file_identities


class _SameFiles:
    """Files, matched by their name as given or by their identity
    (``os.stat``, links followed); a file whose identity cannot be read is
    matched by its name alone."""

    def __init__(self) -> None:
        self._names: set[str] = set()
        self._identities: set[tuple[int, int]] = set()

    @staticmethod
    def _identity(path: str) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def add(self, path: str) -> None:
        self._names.add(path)
        identity = self._identity(path)
        if identity is not None:
            self._identities.add(identity)

    def __contains__(self, path: object) -> bool:
        return (path in self._names
                or self._identity(path) in self._identities)


class VMTeardown:
    """
    One VM's teardown (:meth:`_teardown_vm`), on the libvirt session the VM
    lives on (``LibVirtSession.teardown_vm``). What it needs of the
    project's config, the directories the config names, it is handed as the
    calls that read them, each made where the teardown needs it: a
    ``ConfigError`` one of them raises comes where it did when the manager
    read them itself.
    """

    def __init__(self, logger, cluster_workdirs, cluster_disk_snapshot_dirs,
                 cluster_memory_snapshot_dirs, split_workdirs,
                 collect_workdirs) -> None:
        self.logger = logger
        self._cluster_workdirs = cluster_workdirs
        self._cluster_disk_snapshot_dirs = cluster_disk_snapshot_dirs
        self._cluster_memory_snapshot_dirs = cluster_memory_snapshot_dirs
        self._split_workdirs = split_workdirs
        self.collect_workdirs = collect_workdirs

    def _teardown_vm(self,
                     session,
                     full_vm_name: str,
                     disk_dirs: list[str] | None,
                     legacy_disks: list[str] | None) -> None:
        """
        Undefine *full_vm_name* and remove the storage it owns — the one
        storage-removal routine of every VM teardown.

        libvirt deletes nothing (see ``DestroyVM.force_undefine_vm``): the
        storage is inventoried while the domain still exists, and only once
        it is positively confirmed gone does
        :func:`~boxman.providers.libvirt.disk_cleanup.remove_vm_storage`
        remove what that inventory says the VM owns. Every file kept is
        named in a warning, and the storage pools that held a removed file
        are refreshed.

        Args:
            session: The libvirt session the VM lives on.
            full_vm_name: Full name of the VM.
            disk_dirs: Where its boot disk family lives; ``None`` to take the
                directories of its attached disks from libvirt.
            legacy_disks: Its config-declared extra disks by name, removed
                only when the domain carries no ownership record at all;
                ``None`` when the config is not known.

        Raises:
            ProvisionError: If the domain's storage cannot be inventoried
                while it still exists, or it cannot be confirmed gone. Its
                storage is left in place either way.
        """
        inventory = self._capture_vm_storage(
            session, full_vm_name, disk_dirs, legacy_disks)

        session.destroy_vm(full_vm_name)
        if not session.confirm_vm_absent(full_vm_name):
            session.destroy_vm(full_vm_name, force=True)

        # Removing storage is gated on a *positive* confirmation that the
        # domain is gone. destroy_vm()'s return value cannot carry that: it
        # reports success when the libvirt query itself could not be
        # answered, so an outage looked like a finished teardown and the
        # qcow2 files were removed out from under a still-running guest.
        if not session.confirm_vm_absent(full_vm_name):
            raise ProvisionError(
                f"{full_vm_name}: could not confirm the domain was "
                f"undefined; leaving its disks in place rather than removing "
                f"storage under a possibly-live guest")

        # what every domain uses, asked once -- by the storage removal, and
        # by the removal of the overlays of its CDROM images its restores
        # left for later -- after the domain is gone: no domain starts using
        # either in between
        scans: list = []

        def paths_in_use():
            if not scans:
                scans.append(session.disk_paths_in_use())
            return scans[0]

        # remove_vm_storage() raises on a filesystem error, which reaches
        # _run_parallel's failure handling. Other domains' overlays are
        # asked about only where one can be removed: in a disk_snapshot_dir
        overlay_dirs = self._cluster_disk_snapshot_dirs()
        try:
            outcome = remove_vm_storage(
                inventory, self._cluster_workdirs(), paths_in_use,
                memory_dirs=[*self._cluster_memory_snapshot_dirs(),
                             *self._split_workdirs()],
                recorded_in_use=lambda: session.snapshot_files_in_use(
                    overlays_too=bool(overlay_dirs)),
                overlay_dirs=overlay_dirs)
        finally:
            # the overlays libvirt made of its CDROM images that its
            # restores left beside them for later, however the storage
            # removal ended: its snapshots went with the domain, and no
            # later command asks for them by its name. What it keeps it
            # names, and keeps on record
            self._remove_pending_iso_overlays(session, full_vm_name,
                                              paths_in_use)
        for path, reason in outcome.kept:
            self.logger.warning(
                f"{full_vm_name}: left {path} in place because {reason}")
        self._name_memory_images_left(full_vm_name, inventory, outcome)
        # The saved inventory and its locator stay while the inventory still
        # protects a kept file, so a retry keeps it too; with nothing kept
        # they have done their job. The inventory goes first (a locator left
        # without it fails a retry closed), and before the pools are
        # refreshed, which would otherwise list it (a directory pool lists
        # hidden files too).
        removed = list(outcome.removed)
        if not outcome.kept:
            if inventory.saved_at:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(inventory.saved_at)
                    if removed:
                        removed.append(inventory.saved_at)
            if inventory.locator_at:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(inventory.locator_at)
        if removed:
            session.refresh_pools_holding(removed)

    def _remove_pending_iso_overlays(self, session, full_vm_name: str,
                                     paths_in_use) -> None:
        """
        Remove the overlays of its CDROM images that restores of
        *full_vm_name*, now undefined, left for later
        (``LibVirtSession.remove_pending_iso_overlays``), on the teardown's
        own scan, *paths_in_use*. Housekeeping: a failure is warned about,
        and what is kept stays on record, where ``snapshot prune --dry-run``
        names it.

        Only a session whose provider keeps VM storage gets here, once it
        has said the domain is gone and what every domain uses, so it is
        not asked whether it can.
        """
        try:
            session.remove_pending_iso_overlays(
                full_vm_name, scan=paths_in_use, gone=True)
        except Exception as exc:
            self.logger.warning(
                f"{full_vm_name}: the overlays of its CDROM images left for "
                f"later removal could not be removed "
                f"({type(exc).__name__}: {exc}); they stay on record, and "
                f"`boxman snapshot prune --dry-run` names them")

    def _name_memory_images_left(self, full_vm_name: str,
                                 inventory: StorageInventory,
                                 outcome) -> None:
        """
        Warn of each memory image of *full_vm_name*'s left after its
        teardown that the teardown did not already name as kept: the image
        is the guest's RAM, and unnamed it would outlive the VM unnoticed.
        The domain is gone, so its snapshots can no longer be restored.

        Two kinds, told apart by what the teardown did, not by where the
        file is:

        * one its snapshots recorded — the ``.raw`` libvirt recorded, or the
          ``.raw.zst`` compression left of it — that is still there: outside
          every cluster workdir and memory_snapshot_dir (left there when a
          cluster's memory_snapshot_dir was changed or unset after the
          snapshot was taken), or not named as boxman names it. One that
          cannot be looked up is named as maybe there.
        * one in a memory_snapshot_dir named as its memory image that none
          of its snapshots recorded, which a teardown never removes by its
          name (:func:`remove_vm_storage`).

        A file is matched by its name as given or by its identity, read with
        ``os.stat`` — never by ``os.path.realpath``, which folds ``..`` past
        a link it cannot read and so can name another file. So an image
        kept, recorded or already named under another name of its file is
        one file, named once.
        """
        reported, recorded_files = _SameFiles(), _SameFiles()
        for path, _reason in outcome.kept:
            reported.add(path)
        for snapshot, recorded in sorted(inventory.memory_images.items()):
            boxman_named = (os.path.basename(recorded)
                            == memory_image_name(full_vm_name, snapshot))
            for path in (recorded, f"{recorded}.zst"):
                recorded_files.add(path)
                what = (f"the memory image of its snapshot '{snapshot}', "
                        f"which can no longer be restored")
                if path in reported:
                    continue
                try:
                    if not entry_exists(path):
                        continue
                except OSError as exc:
                    reported.add(path)
                    self.logger.warning(
                        f"{full_vm_name}: could not tell whether {path} is "
                        f"still there ({exc}) — {what}; if it is, remove it "
                        f"by hand")
                    continue
                reported.add(path)
                why = ("it is outside every cluster workdir and "
                       "memory_snapshot_dir, where a teardown removes "
                       "nothing" if boxman_named else
                       "it is not named as boxman names the memory image of "
                       "that snapshot, so no teardown removes it")
                self.logger.warning(
                    f"{full_vm_name}: left {path} in place because {why} — "
                    f"{what}; remove it by hand")

        for memory_dir in [*self._cluster_memory_snapshot_dirs(),
                           *self._split_workdirs()]:
            try:
                found = memory_image_candidates(memory_dir, full_vm_name)
            except OSError as exc:
                self.logger.warning(
                    f"{full_vm_name}: could not list {memory_dir} ({exc}), a "
                    f"memory_snapshot_dir: a memory image of it there that "
                    f"none of its snapshots recorded is not named")
                continue
            for path in found:
                if path in reported or path in recorded_files:
                    continue
                reported.add(path)
                self.logger.warning(
                    f"{full_vm_name}: left {path} in place because none of "
                    f"its snapshots recorded it, though it is named as one "
                    f"of its memory images — another VM's full name can "
                    f"begin with this one's; remove it by hand if it is "
                    f"this VM's")

    def _capture_vm_storage(self,
                            session,
                            full_vm_name: str,
                            disk_dirs: list[str] | None,
                            legacy_disks: list[str] | None,
                            ) -> StorageInventory:
        """
        Inventory *full_vm_name*'s storage before it is undefined: its block
        devices in both definitions, its ownership records, the backing
        chain of each of its disks, its boot-disk family, the memory images
        and (with a disk_snapshot_dir set) the overlays its snapshots
        recorded, and the identity of every one of those files.

        A domain already gone (an interrupted teardown being retried) is
        inventoried by name only, and its ownership state is *unknown*, not
        "none": whatever record it carried went with it, so its disks are
        never taken for a legacy domain's.

        Raises:
            ProvisionError: If the domain exists but its block devices cannot
                be read — tearing it down blind could remove a CD-ROM or a
                disk that is not its own.
        """
        rows = session.vm_storage_devices(full_vm_name)
        exists = True
        if rows is None:
            if not session.confirm_vm_absent(full_vm_name):
                raise ProvisionError(
                    f"{full_vm_name}: could not read its block devices from "
                    f"libvirt; leaving it defined and its storage in place "
                    f"rather than removing storage blind")
            # already undefined (a teardown that was interrupted): decide
            # with what the interrupted attempt saved before it undefined
            # the domain — its chains read again, now — or, if nothing was
            # saved, by name, keeping all but boxman's own artifact types
            # (remove_vm_storage)
            if disk_dirs is None:
                disk_dirs = self._vm_disk_dirs(full_vm_name, [])
            saved = self._load_saved_inventory(full_vm_name, disk_dirs)
            if saved is not None:
                return self._with_current_chains(
                    session, self._with_boot_family_now(saved, disk_dirs))
            rows, exists = [], False

        disk_sources, media_sources = [], []
        targets: dict[str, str] = {}
        for row in rows:
            if row.type not in LOCAL_SOURCE_TYPES or row.source == '-':
                continue
            bucket = disk_sources if row.device == 'disk' else media_sources
            if row.source not in bucket:
                bucket.append(row.source)
            if row.device == 'disk':
                targets.setdefault(row.source, row.target)

        records, records_state = None, RECORDS_UNKNOWN
        if exists:
            try:
                records = session.vm_disk_records(full_vm_name)
            except ProvisionError as exc:
                self.logger.warning(
                    f"{full_vm_name}: {exc}; none of its extra disks will be "
                    f"removed")
                records_state = RECORDS_UNREADABLE
            else:
                records_state = (RECORDS_NONE if records is None
                                 else RECORDS_PRESENT)

        # the memory file each snapshot recorded: the only ones a teardown
        # removes from a memory_snapshot_dir (remove_vm_storage), and named
        # when left where it removes nothing
        memory_images: dict[str, str] = {}
        if exists:
            recorded = session.snapshot_memory_images(full_vm_name)
            if recorded is None:
                self.logger.warning(
                    f"{full_vm_name}: could not read its snapshots, so none "
                    f"of its memory images in a memory_snapshot_dir will be "
                    f"removed, and one recorded elsewhere will not be named")
            else:
                memory_images = recorded

        # every disk's chain, the boot disk's included, and every media
        # source's: a qcow2 CD-ROM can be built on a file the vm also
        # attaches as a disk. What may be removed is decided across all of
        # them (remove_vm_storage).
        sources = [*disk_sources, *media_sources]
        chains = session.backing_chains(sources) if sources else {}

        if disk_dirs is None:
            disk_dirs = self._vm_disk_dirs(full_vm_name, disk_sources)

        # decided with at capture and, for a domain undefined with nothing
        # saved, by the name-based fallback: a cluster workdir that cannot
        # be listed stops the teardown — before the undefine, at capture.
        # Any other directory (an adopted disk's, a root-owned 0711
        # /var/lib/libvirt/images) holds nothing that could be removed —
        # every file outside the cluster workdirs is refused — so one that
        # cannot be listed, once proved none of them, holds no candidates.
        found: set[str] = set()
        for workdir in disk_dirs:
            try:
                found.update(boot_family_candidates(workdir, full_vm_name))
            except OSError as exc:
                if self._none_of_the_cluster_workdirs(full_vm_name, workdir,
                                                      exists):
                    self.logger.debug(
                        f"{full_vm_name}: could not list {workdir} ({exc}); "
                        f"it is outside every cluster workdir, where nothing "
                        f"is removed")
                    continue
                raise ProvisionError(
                    f"{full_vm_name}: could not list {workdir} ({exc}), "
                    f"which holds its boot disk, overlays and memory files; "
                    + ("leaving it defined and its storage in place"
                       if exists else "leaving its storage in place")
                    + " — make that directory readable, then retry") from exc
        if self._cluster_disk_snapshot_dirs():
            # a disk in a disk_snapshot_dir is built on a boot disk in a
            # workdir no listing above may have read: the layers under its
            # own disks are its family one by one, under its names — their
            # directories are never swept for them
            found.update(
                layer for source in disk_sources
                if os.path.basename(source).startswith(f"{full_vm_name}.")
                for layer in (chains or {}).get(source, ())
                if os.path.basename(layer).startswith(f"{full_vm_name}."))
        boot_family = sorted(found)

        # the overlays each snapshot recorded: with its disks and the layers
        # below them, the only files a teardown removes from a
        # disk_snapshot_dir, which it never lists — another VM's full name
        # can begin with this one's and a dot (remove_vm_storage)
        overlays: dict[str, list[str]] | None = None
        overlays_unread = False
        if exists and self._cluster_disk_snapshot_dirs():
            overlays = session.snapshot_overlay_files(full_vm_name)
            if overlays is None:
                overlays_unread = True
                self.logger.warning(
                    f"{full_vm_name}: could not read the overlays its "
                    f"snapshots recorded, one of which can be built on any "
                    f"of its files, so nothing in a disk_snapshot_dir will be "
                    f"removed, nor what that is built on")
        # and what those only a snapshot records are built on: kept, one
        # keeps that too (remove_vm_storage). Unread, so are their chains,
        # which keeps everything: any of its files can be under one.
        recorded_only = snapshot_only_overlays(overlays, sources)
        if overlays_unread:
            overlay_chains = None
        else:
            overlay_chains = (session.backing_chains(recorded_only)
                              if recorded_only else {})
        if overlay_chains is not None:
            # gone already: saved as built on nothing, which a retry tells
            # apart from one it knows nothing of
            for overlay in recorded_only:
                overlay_chains.setdefault(overlay, [])

        files = [*disk_sources, *boot_family, *(legacy_disks or ()),
                 *(record.source for record in records or ()),
                 *(layer for chain in (chains or {}).values()
                   for layer in chain),
                 *(path for recorded in memory_images.values()
                   for path in (recorded, f"{recorded}.zst")),
                 *(path for paths in (overlays or {}).values()
                   for path in paths),
                 *(layer for chain in (overlay_chains or {}).values()
                   for layer in chain)]
        inventory = StorageInventory(
            vm_name=full_vm_name,
            disk_sources=disk_sources,
            media_sources=media_sources,
            records=records,
            records_state=records_state,
            chains=chains,
            boot_family=boot_family,
            legacy_disks=legacy_disks,
            identities=file_identities(files),
            targets=targets,
            memory_images=memory_images,
            overlays=overlays,
            overlay_chains=overlay_chains,
        )
        if exists:
            # saved before the undefine, which drops what it was read from;
            # a retry after an interruption decides with it. Beside the boot
            # disk, with a locator that leads a retry to it wherever that is.
            save_dir = next(
                (os.path.dirname(path) for path in disk_sources
                 if os.path.basename(path).startswith(f"{full_vm_name}.")),
                disk_dirs[0] if disk_dirs else None)
            if save_dir is not None:
                self._save_teardown_inventory(inventory, save_dir)
        return inventory

    def _none_of_the_cluster_workdirs(self, full_vm_name: str,
                                      directory: str, exists: bool) -> bool:
        """
        Whether *directory*, which could not be listed, is proved to be none
        of the cluster workdirs.

        Told by identity — device and inode, symlinks followed — which sees
        through an alias or a bind mount where a path comparison cannot, and
        never guessed: ``os.path.realpath`` answers with the unresolved path
        when a lookup fails, and a workdir configured as ``hidden/work ->
        real`` under an unsearchable ``hidden`` read as another directory
        than ``real``, which was then skipped. Only "not there" is an
        answer: a workdir that does not exist cannot be *directory*, and a
        *directory* gone since it failed to list holds nothing.

        Raises:
            ProvisionError: If *directory* or a cluster workdir cannot be
                resolved — never taken for "none of them".
        """
        leaving = ("leaving it defined and its storage in place" if exists
                   else "leaving its storage in place")

        def identity(path: str, question: str) -> tuple[int, int] | None:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: could not resolve {path} ({exc}) to "
                    f"tell {question}; {leaving} — make it accessible, then "
                    f"retry") from exc
            return (st.st_dev, st.st_ino)

        target = identity(
            os.path.expanduser(directory),
            "whether this directory, which could not be listed either, is "
            "a cluster workdir")
        if target is None:
            return True
        for workdir in self._cluster_workdirs():
            if identity(os.path.expanduser(workdir),
                        f"whether this cluster workdir is {directory}, which "
                        f"could not be listed") == target:
                return False
        return True

    def _save_teardown_inventory(self, inventory: StorageInventory,
                                 save_dir: str) -> None:
        """
        Save *inventory* in *save_dir*, beside the vm's boot disk, and its
        locator under boxman's per-user state dir, keyed by the full vm
        name, both before the undefine: through the locator a retry finds
        the inventory even when the boot disk was outside every directory
        the retry itself would search. An inventory that an earlier locator
        named elsewhere described an earlier definition of the vm; it is
        superseded, and removed.

        Raises:
            ProvisionError: If either cannot be written. The domain stays
                defined: a teardown interrupted after the undefine could not
                be retried safely.
        """
        vm = inventory.vm_name
        locator = teardown_locator_path(teardown_locator_dir(), vm)
        superseded = None
        with contextlib.suppress(OSError, ValueError, RecursionError):
            superseded = read_teardown_locator(locator, vm)
        try:
            saved_at = save_teardown_inventory(inventory, save_dir)
            save_teardown_locator(locator, vm, saved_at)
        except OSError as exc:
            raise ProvisionError(
                f"{vm}: could not save its teardown inventory in {save_dir} "
                f"and record where it is at {locator} ({exc}); leaving it "
                f"defined, since a teardown interrupted after the undefine "
                f"could not be retried safely") from exc
        inventory.saved_at, inventory.locator_at = saved_at, locator
        if (superseded is not None and os.path.realpath(superseded)
                != os.path.realpath(saved_at)):
            try:
                os.remove(superseded)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.logger.warning(
                    f"{vm}: could not remove {superseded}, the teardown "
                    f"inventory of an earlier definition of it ({exc})")

    def _load_saved_inventory(self, full_vm_name: str,
                              disk_dirs: list[str]) -> StorageInventory | None:
        """
        The teardown inventory an earlier, interrupted teardown of
        *full_vm_name* saved, or ``None`` if it saved none.

        Found through its locator, which records where it was saved beside
        the boot disk, wherever that was — never passed over for another.
        With no locator at all (boxman's state dir was cleared), one in
        *disk_dirs* is used. Only a file confirmed not there is absent
        (:func:`entry_exists`): one that cannot be looked up is never taken
        for "none saved".

        Raises:
            ProvisionError: If the locator, or the inventory it or
                *disk_dirs* lead to, cannot be looked up or read — a locator
                whose inventory is missing included. The inventory's
                protections cannot be honoured blind, so nothing is removed;
                check what should stay, then remove the files named.
        """
        locator = teardown_locator_path(teardown_locator_dir(), full_vm_name)
        try:
            located = entry_exists(locator)
        except OSError as exc:
            raise ProvisionError(
                f"{full_vm_name}: the teardown locator at {locator} could "
                f"not be looked up ({exc}); leaving its storage in place — "
                f"make it readable again, or check what should stay and "
                f"remove that file") from exc
        if located:
            try:
                path = read_teardown_locator(locator, full_vm_name)
            except (OSError, ValueError, RecursionError) as exc:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"could not be read ({exc}); leaving its storage in "
                    f"place — check what should stay, then remove that "
                    f"file") from exc
            try:
                present = entry_exists(path)
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"names an inventory at {path}, which could not be "
                    f"looked up ({exc}); leaving its storage in place — make "
                    f"it readable again, or check what should stay and "
                    f"remove both files") from exc
            if not present:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"names an inventory at {path}, which is missing; "
                    f"leaving its storage in place — check what should "
                    f"stay, then remove {locator}")
            inventory = self._read_saved_inventory(full_vm_name, path,
                                                   locator)
            inventory.locator_at = locator
            return inventory
        for directory in disk_dirs:
            path = teardown_inventory_path(directory, full_vm_name)
            try:
                present = entry_exists(path)
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: {path}, where an earlier attempt would "
                    f"have saved its teardown inventory, could not be looked "
                    f"up ({exc}); leaving its storage in place — make it "
                    f"readable again and retry") from exc
            if present:
                return self._read_saved_inventory(full_vm_name, path, None)
        return None

    def _read_saved_inventory(self, full_vm_name: str, path: str,
                              locator: str | None) -> StorageInventory:
        """:func:`load_teardown_inventory` of *path*, which *locator* (if
        any) led to; a file that cannot be read raises ProvisionError."""
        try:
            inventory = load_teardown_inventory(path, full_vm_name)
        except (OSError, ValueError, KeyError, TypeError,
                RecursionError) as exc:
            named = f" (named by the locator {locator})" if locator else ""
            remove = f"remove it and {locator}" if locator else (
                "remove that file")
            raise ProvisionError(
                f"{full_vm_name}: the teardown inventory an earlier attempt "
                f"saved at {path}{named} could not be read ({exc}); leaving "
                f"its storage in place — check what should stay, then "
                f"{remove}") from exc
        self.logger.info(
            f"{full_vm_name}: already undefined; deciding its storage with "
            f"the inventory saved at {path}")
        return inventory

    @staticmethod
    def _with_boot_family_now(saved: StorageInventory,
                              disk_dirs: list[str]) -> StorageInventory:
        """
        *saved*, with its boot-disk family listed again in *disk_dirs*, the
        directories this retry looks in, for the files the first attempt
        inventoried (by the path their identity was saved under).

        A first attempt that kept the boot disk as outside every cluster
        workdir -- the workdir edited after the VM was made -- saved a
        family listed elsewhere. Once the workdir is corrected, the retry
        finds the disk where it looks, and rule 1 decides it: against the
        identity saved, the in-use scan and every other protection, as at a
        first teardown. A file there the first attempt did not inventory is
        not added, and a directory that cannot be listed adds nothing.
        """
        found = set(saved.boot_family)
        for directory in disk_dirs:
            try:
                found.update(path for path in boot_family_candidates(
                    directory, saved.vm_name) if path in saved.identities)
            except OSError:
                continue
        if found == set(saved.boot_family):
            return saved
        return dataclasses.replace(saved, boot_family=sorted(found))

    def _with_current_chains(self, session,
                             saved: StorageInventory) -> StorageInventory:
        """
        *saved*, with the backing chains of what is left of its sources read
        again, now.

        A saved inventory carries what a retry can no longer read once the
        domain is gone — its devices, its ownership records and their state,
        the targets, the legacy decision, the identity of every file — but
        not what those files depend on: an image the first attempt kept may
        have been rebased since, in place, on the same inode, and a chain it
        was removing head first may have lost its top. So every saved source
        still there has its chain read again. A disk source removed since
        stands for the topmost layer of its saved chain that is still there,
        whose chain is read in its place: what is left of the disk keeps its
        target, its record and its dependencies. A media source gone since
        has no chain — boxman never removes one, and nothing depends on an
        image that is not there. A chain that cannot be read makes them all
        unknown (``None``), which keeps everything. The overlays only its
        snapshots recorded are read again too, and decided with only as
        they were saved (:meth:`_overlay_chains_now`); what of them this
        retry found is saved first.
        """
        sources = [*saved.disk_sources, *saved.media_sources]
        chains = self._chains_left(
            session, session.backing_chains(sources) if sources else {},
            saved.disk_sources, saved.chains)
        overlay_chains, found = self._overlay_chains_now(session, saved,
                                                         sources)
        if found:
            # before anything is removed, as the next retry may find those
            # files gone. Where it was found, alone: its locator, if it has
            # one, names it already
            saved = dataclasses.replace(saved, **found)
            try:
                save_teardown_inventory(saved,
                                        os.path.dirname(saved.saved_at))
            except OSError as exc:
                raise ProvisionError(
                    f"{saved.vm_name}: could not save what this retry found "
                    f"to its teardown inventory at {saved.saved_at} ({exc}); "
                    f"leaving its storage in place") from exc
        return dataclasses.replace(saved, chains=chains,
                                   overlay_chains=overlay_chains)

    def _overlay_chains_now(self, session, saved: StorageInventory,
                            sources: list[str],
                            ) -> tuple[dict[str, list[str]] | None,
                                       dict[str, object]]:
        """
        The chains of the overlays only *saved*'s snapshots recorded, read
        again, now, for a retry to decide with — or ``None``, which keeps
        everything — and what of them to save.

        A retry decides only with chains read now that agree with those
        saved, which are never rewritten. A teardown removes heads first,
        so what an interruption leaves of a saved chain is its bottom part,
        built as it was: the chain of its topmost layer still there, read
        now, is the saved chain from that layer down. A layer rebased or
        replaced since, or one gone at first (saved as ``[]``) and back, is
        not what was decided with, and what depends on what cannot be told
        again: that is saved, and every retry after keeps everything too,
        should those files go. A chain that cannot be read, or a recorded
        overlay with no chain saved, keeps everything this time. Saved as
        ``None`` (none could be read), nothing was removed, so they are read
        as at capture, all of them still there — and saved, for the retries
        after this one to decide with; unless the overlays themselves could
        not be read at capture, which no retry can do, the domain gone: then
        every retry keeps everything.

        Returns:
            ``(chains, found)``: the chains to decide with, or ``None``; and
            the inventory's fields to save before anything is removed
            (empty: none).
        """
        def changed(reason: str) -> None:
            self.logger.warning(
                f"{saved.vm_name}: {reason}; what depends on what cannot be "
                f"told, so no retry removes anything of it")

        if saved.overlay_chains_changed:
            changed(saved.overlay_chains_changed)
            return None, {}
        known = saved.overlay_chains
        heads = list(dict.fromkeys([
            *snapshot_only_overlays(saved.overlays, sources),
            *(known or {})]))
        if known is None and saved.overlays is None:
            self.logger.warning(
                f"{saved.vm_name}: the overlays its snapshots recorded could "
                f"not be read when the teardown began, and cannot be now, so "
                f"no retry removes anything one of them may be built on")
            return None, {}
        if known is None:
            now = session.backing_chains(heads) if heads else {}
            gone = [head for head in heads if now is not None
                    and head not in now]
            if gone:
                self.logger.warning(
                    f"{saved.vm_name}: {gone[0]}, an overlay a snapshot of it "
                    f"recorded, is gone, and no chain was saved for it")
            if now is None or gone:
                return None, {}
            return now, {"overlay_chains": now}
        chains: dict[str, list[str]] = {}
        unknown = False
        for head in heads:
            if head not in known:
                self.logger.warning(
                    f"{saved.vm_name}: no chain was saved for {head}, an "
                    f"overlay a snapshot of it recorded")
                unknown = True
                continue
            # [] — gone at first: it is read once more, and must be gone
            layers = known[head]
            for index, layer in enumerate(layers or [head]):
                now = session.backing_chains([layer])
                if now is None:
                    unknown = True
                    break
                if layer not in now:
                    continue      # removed since, from the top
                if now[layer] != layers[index:]:
                    built_on = ' -> '.join(now[layer][1:]) or 'nothing'
                    reason = (
                        f"{layer}, of an overlay a snapshot of it recorded, "
                        f"was built on "
                        f"{' -> '.join(layers[index + 1:]) or 'nothing'} "
                        f"when its teardown began, and on {built_on} at a "
                        f"retry" if layers else
                        f"{layer}, an overlay a snapshot of it recorded, was "
                        f"not there when its teardown began, and was built "
                        f"on {built_on} at a retry")
                    changed(reason)
                    return None, {"overlay_chains_changed": reason}
                chains[layer] = now[layer]
                break
        return (None if unknown else chains), {}

    @staticmethod
    def _chains_left(session, chains: dict[str, list[str]] | None,
                     heads: list[str],
                     saved: dict[str, list[str]] | None,
                     ) -> dict[str, list[str]] | None:
        """
        *chains*, as read now, with each of *heads* removed since mapped to
        the chain of the topmost layer of its *saved* one that is still
        there; ``None`` when one cannot be read.
        """
        for head in heads:
            if chains is None:
                break
            if head in chains:
                continue
            for layer in (saved or {}).get(head, [])[1:]:
                below = session.backing_chains([layer])
                if below is None or layer in below:
                    chains = (None if below is None
                              else {**chains, head: below[layer]})
                    break
        return chains

    def _vm_disk_dirs(self,
                      full_vm_name: str,
                      disk_files: list[str]) -> list[str]:
        """
        Return the directories that hold *full_vm_name*'s disk files, as
        libvirt reported them (``virsh domblklist``).

        Used for VMs that no longer appear in conf.yml, whose workdir
        can therefore not be resolved from the config. Falls back to
        every workdir known to the project config when the domain
        cannot be queried (e.g. already undefined) — the boot-disk family
        is found by names anchored at the VM name, so looking in extra
        directories is harmless.

        Args:
            full_vm_name: Full name of the VM.
            disk_files: The sources of its disk devices.
        """
        dirs = {os.path.dirname(path) for path in disk_files}
        if not dirs:
            self.logger.warning(
                f"could not query disk paths for {full_vm_name} from "
                f"libvirt; falling back to all configured workdirs")
            dirs.update(self.collect_workdirs())
        return sorted(dirs)


def retire_stale_teardown_locator(full_vm_name: str, logger) -> None:
    """
    Remove *full_vm_name*'s teardown locator if the inventory it names no
    longer exists, for ``destroy``
    (``VMsMixin._retire_stale_teardown_locators``, which says why); keep it,
    named in a warning on *logger*, if it cannot be read or that inventory
    cannot be confirmed gone.
    """
    locator = teardown_locator_path(teardown_locator_dir(),
                                    full_vm_name)
    try:
        inventory = read_teardown_locator(locator, full_vm_name)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning(
            f"{full_vm_name}: left the teardown locator {locator} "
            f"in place: it could not be read ({exc})")
        return
    try:
        gone = not entry_exists(inventory)
    except OSError as exc:
        logger.warning(
            f"{full_vm_name}: left the teardown locator {locator} "
            f"in place: whether the inventory it names, "
            f"{inventory}, is gone could not be told ({exc})")
        return
    if not gone:
        return
    try:
        os.remove(locator)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            f"{full_vm_name}: could not remove the teardown "
            f"locator {locator} ({exc})")
        return
    logger.info(
        f"{full_vm_name}: removed the teardown locator of "
        f"{inventory}, which went with the workspace")
