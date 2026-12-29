"""``boxman snapshot prune``: the snapshot files of this project's VMs that
no snapshot records and no domain uses any more (#294), listed, and removed
after a prompt."""

from __future__ import annotations

import os

from boxman.exceptions import ConfigError, SnapshotError
from boxman.providers.libvirt.snapshot_prune import (
    REMOVABLE,
    Entry,
    scan_failures,
)


class SnapshotPruneMixin:

    def snapshot_prune(self, cli_args) -> None:
        """
        ``boxman snapshot prune``: list the files a snapshot of the
        selected VMs left in the project's snapshot directories, each
        ``removable``, ``kept`` with the reason, or ``unknown``
        (:func:`snapshot_prune.decide`), and what removing the removable
        ones would reclaim; then remove those, after a prompt that lists
        them unless ``-y`` (:func:`snapshot_prune.prune`: each only while
        it is still the file listed, newest layer first). ``--dry-run``
        lists them and changes nothing.

        Given *PATH*\\ s, only those, all or nothing: one that is not
        removable -- a removable one not named counts as staying, so what
        it is built on is not removable -- stops everything.

        Without a path, and unless ``--kind`` leaves overlays out, the
        overlays of the selected VMs' CD-ROM images that their restores
        left for later removal (``pending_overlays``) go too: through the
        removal a ``snapshot take`` or a teardown runs, behind its own
        checks, on one fresh scan of every domain
        (``LibVirtSession.remove_pending_iso_overlays``). Prune itself
        never removes a file beside an image, nor one such a record names.

        The directories, de-duplicated by identity, are each selected
        cluster's workdir (and where an earlier boxman resolved it through
        a symlink and ``..``, which held its memory images: #294), its
        ``disk_snapshot_dir`` and ``memory_snapshot_dir``, those set
        before -- a storage pool boxman
        defined for its ``disk_snapshot_dir`` is still on one, or a snapshot
        records an overlay or a memory image there under the name a take
        gives it -- but never the image cache, the directory of a domain's
        CD-ROM or other media source, or a mount point one is under.

        Raises:
            ConfigError: an unknown ``--cluster``.
            SnapshotError: a directory could not be listed, or a scan failed:
                every file is ``unknown``, the table is printed all the same,
                and nothing is pruned; a path named is not removable, and
                nothing is pruned; or a removal failed, after all the others.
        """
        dry_run = bool(getattr(cli_args, 'dry_run', False))
        named = [os.path.abspath(os.path.expanduser(path))
                 for path in getattr(cli_args, 'paths', None) or []]
        kinds = getattr(cli_args, 'kinds', None)
        min_age = getattr(cli_args, 'min_age', 3600)
        self._update_sessions_with_runtime()
        try:
            targets = self._select_vm_targets(cli_args)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        cluster_filter = getattr(cli_args, 'cluster', None)
        notes = [f"skipped docker-compose cluster {name}: its snapshots are "
                 f"container images" for name in self._compose_clusters
                 if cluster_filter in (None, name)]
        if not targets:
            for note in notes:
                print(f"note: {note}")
            print("no VM matched the --cluster/--vms selection")
            if named:
                raise SnapshotError(
                    "nothing was pruned: " + "; ".join(
                        f"{path}: no VM is selected" for path in named))
            return
        clusters = list(dict.fromkeys(cluster for _f, cluster, _v, _w
                                      in targets))
        session = self.session_for_cluster(clusters[0])
        entries, listing, scans, refused, waiting = session.prune_plan(
            clusters, targets, named, kinds, min_age, cli_args, notes,
            config=self.config, vm_clusters=self._vm_clusters,
            cluster_disk_snapshot_dir=self.cluster_disk_snapshot_dir,
            cluster_memory_snapshot_dir=self.cluster_memory_snapshot_dir,
            split_workdirs=self._split_workdirs,
            format_bytes=self._format_bytes,
            app_config=getattr(self, 'app_config', None))
        if dry_run:
            print("dry run: nothing was changed")
        failed = scan_failures(listing, scans)
        if failed:
            raise SnapshotError("nothing was pruned: " + "; ".join(failed))
        if refused:
            raise SnapshotError("nothing was pruned: " + "; ".join(refused))
        if dry_run:
            return
        chosen = [entry for entry in entries if entry.status == REMOVABLE]
        if not chosen and not waiting:
            print("nothing to prune")
            return
        if not self._prune_confirmed(cli_args, chosen, waiting):
            return
        session.prune_apply(chosen, waiting, format_bytes=self._format_bytes)

    def _prune_confirmed(self, cli_args, chosen: list[Entry],
                         waiting: dict[str, list[str]]) -> bool:
        """List what is about to be removed, and ask, unless ``-y``."""
        fmt = self._format_bytes
        if chosen:
            print(f"These files will be removed (reclaiming "
                  f"{fmt(sum(entry.size for entry in chosen))}):\n")
            for entry in sorted(chosen, key=lambda e: e.path):
                print(f"  {entry.path}")
            print()
        if waiting:
            print(f"{'And these' if chosen else 'These'} overlays of CD-ROM "
                  f"images, which restores left for later removal, each once "
                  f"a scan of every domain finds nothing uses it, as `boxman "
                  f"snapshot take` removes them:\n")
            for vm in sorted(waiting):
                for layer in waiting[vm]:
                    print(f"  {layer}")
            print()
        if getattr(cli_args, 'yes', False):
            return True
        try:
            answer = input("Proceed? [y/N] ").strip().lower()
        except EOFError:
            print("No input available, aborted.")
            return False
        if answer not in ("y", "yes"):
            print("Aborted.")
            return False
        return True
