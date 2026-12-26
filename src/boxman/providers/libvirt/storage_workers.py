"""
The workers ``snapshot collapse`` and ``storage compact`` run on each VM,
each in a process of its own (``_run_parallel``), through its cluster's
session: :meth:`LibVirtSession.collapse_vm` and
:meth:`LibVirtSession.compact_vm`. Each builds the libvirt managers it needs
from the provider config it is given, importing them in its body.
"""
import os

from boxman import log
from boxman.exceptions import SnapshotError


class StorageWorkers:
    """The two workers, as the manager held them."""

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
