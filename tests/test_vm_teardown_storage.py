"""
The storage-removal routine shared by every VM teardown (#208).

``deprovision`` / ``destroy`` / ``provision --force`` / ``up --force`` reach
it through ``_destroy_vm_and_disks``, ``update`` through
``_destroy_removed_vm``. libvirt deletes nothing any more; these tests drive
the routine with real files in a temporary workdir and a mocked session.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from boxman import config_cache
from boxman.exceptions import ConfigError, ProvisionError
from boxman.providers.libvirt import disk_cleanup
from boxman.providers.libvirt.disk_ownership import (
    ROLE_ADOPTED,
    ROLE_DATA,
    DiskRecord,
)
from boxman.providers.libvirt.pending_overlays import PendingOverlays
from boxman.providers.libvirt.session import LibVirtSession
from boxman.providers.libvirt.snapshot import SnapshotManager
from boxman.providers.libvirt.virsh_parse import DomblkRow
from boxman.utils import fs_safety
from conftest import domain_listing, domain_uuid, make_bare_manager
from fakes.libvirt_host import FakeHost
from fakes.sessions import session_double
from fakes.shell_doubles import shell_answered_by

pytestmark = pytest.mark.unit

VM = 'bprj__demo__bprj_cluster_1_web'
OTHER = 'bprj__demo__bprj_cluster_1_db'


def _file(path, content=b'data'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _record(name, path, role=ROLE_DATA, target='vdb'):
    return DiskRecord(name=name, target=target, role=role, source=str(path))


#: default for ``_Teardown(chains=...)``: every disk that exists a
#: standalone image; one that does not is left out, as the host's answer
#: leaves out a source confirmed absent
STANDALONE = object()


def _live(table):
    """``backing_chains`` as the host would answer it now: each requested
    source that exists, with its chain from *table* (standalone when not
    listed); a source that does not exist is left out (confirmed absent),
    and a chain with a missing layer cannot be read."""
    table = {str(k): [str(layer) for layer in v] for k, v in table.items()}

    def chains(sources):
        answer = {}
        for source in map(str, sources):
            if not os.path.lexists(source):
                continue
            layers = table.get(source, [source])
            if not all(os.path.lexists(layer) for layer in layers):
                return None
            answer[source] = layers
        return answer
    return chains


needs_qemu_img = pytest.mark.skipif(shutil.which('qemu-img') is None,
                                    reason='needs qemu-img')

#: a directory mode 000 stops only a non-root lookup
unless_root = pytest.mark.skipif(os.geteuid() == 0,
                                 reason='root searches a mode-000 directory')


def _link(target, path):
    """*path* made another name of the file *target* (a hard link): the
    same file, which no resolved path can tell is the same."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.link(target, path)
    return path


def _virsh_result(stdout='', ok=True):
    result = MagicMock(name='invoke.Result')
    result.stdout, result.stderr, result.ok = stdout, '', ok
    return result


def _image(path, backing=None):
    """A real qcow2 image, built on *backing* when given."""
    path.parent.mkdir(parents=True, exist_ok=True)
    command = ['qemu-img', 'create', '-q', '-f', 'qcow2']
    if backing is not None:
        command += ['-b', str(backing), '-F', 'qcow2', str(path)]
    else:
        command += [str(path), '1M']
    subprocess.run(command, check=True)
    return path


def _production_chains(t):
    """Have *t*'s session read backing chains the way production does:
    ``LibVirtSession.backing_chains`` running the real ``qemu-img`` and
    shell probes on this host, local runtime, no sudo. Its ``virsh`` fails
    every call -- what libvirt answers for these files, in no storage pool
    (#221) -- so the host's own libvirt is never asked."""
    t.session.backing_chains.side_effect = LibVirtSession(
        config={'provider': {'libvirt': {'virsh_cmd': 'false'}}}
    ).backing_chains


class _Teardown:
    """A bare manager whose session reports *disks* and *media* for VM (or
    exactly *rows*, e.g. a live and a persistent definition that differ).
    ``chains=None`` makes the backing chains unreadable."""

    def __init__(self, workdir, *, disks=(), media=(), rows=None,
                 records=None, records_error=None, in_use=None,
                 chains=STANDALONE, memory_snapshot_dir=None,
                 memory_images=None, recorded_in_use=None,
                 disk_snapshot_dir=None, overlays=()):
        self.workdir = workdir
        cluster = {'workdir': str(workdir)}
        if memory_snapshot_dir is not None:
            cluster['memory_snapshot_dir'] = str(memory_snapshot_dir)
        if disk_snapshot_dir is not None:
            cluster['disk_snapshot_dir'] = str(disk_snapshot_dir)
        self.mgr = make_bare_manager(
            {'project': 'demo', 'clusters': {'cluster_1': cluster}})
        session = self.session = session_double()
        session.vm_storage_devices.return_value = rows if rows is not None else (
            [DomblkRow('file', 'disk', f'vd{chr(97 + i)}', str(p))
             for i, p in enumerate(disks)]
            + [DomblkRow('file', 'cdrom', f'sd{chr(97 + i)}', str(p))
               for i, p in enumerate(media)])
        session.confirm_vm_absent.return_value = True
        if chains is STANDALONE:
            session.backing_chains.side_effect = _live({})
        else:
            session.backing_chains.return_value = chains
        session.disk_paths_in_use.return_value = (
            {} if in_use is None else in_use)
        session.snapshot_memory_images.return_value = (
            {} if memory_images is None else memory_images)
        # the overlays its snapshots recorded; None: they cannot be read
        session.snapshot_overlay_files.return_value = (
            None if overlays is None else dict(overlays))
        session.snapshot_files_in_use.return_value = (
            disk_cleanup.FilesInUse() if recorded_in_use is None
            else recorded_in_use)
        # the teardown logs through its session, whose logger is the
        # manager's in a run: both are boxman's log
        session.logger = self.mgr.logger
        self.mgr.session_for_cluster = MagicMock(return_value=session)
        self.mgr.provider = session
        session.vm_disk_records.return_value = records
        session.vm_disk_records.side_effect = records_error

    def deprovision(self, config_disks=()):
        self.mgr._destroy_vm_and_disks(
            'cluster_1', {'workdir': str(self.workdir)}, 'web',
            {'disks': list(config_disks)})

    def update_remove(self):
        self.mgr._destroy_removed_vm(VM)

    @property
    def warnings(self):
        return ' '.join(str(c.args[0])
                        for c in self.mgr.logger.warning.call_args_list)


class TestOrdinaryTeardown:

    def test_boot_disk_overlay_memory_file_and_data_disk_are_removed(
            self, tmp_path):
        base = _file(tmp_path / f'{VM}.qcow2')
        overlay = _file(tmp_path / f'{VM}.s1')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[overlay, data],
                      records=[_record('disk01', data)])

        t.deprovision([{'name': 'disk01'}])

        assert sorted(p.name for p in tmp_path.iterdir()) == []
        assert not (base.exists() or overlay.exists() or memory.exists()
                    or data.exists())
        assert t.warnings == ''

    def test_the_pools_that_held_them_are_refreshed(self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])

        t.deprovision()

        # the saved inventory too: it was removed before the refresh, which
        # would otherwise list it
        t.session.refresh_pools_holding.assert_called_once_with(
            [str(boot), str(tmp_path / f'.boxman-teardown-{VM}.json')])

    def test_no_refresh_when_nothing_was_removed(self, tmp_path):
        t = _Teardown(tmp_path, disks=[], records=[])

        t.deprovision()

        t.session.refresh_pools_holding.assert_not_called()

    def test_a_data_disk_moved_by_a_snapshot_goes_with_its_chain(
            self, tmp_path):
        """provision -> snapshot take -> deprovision leaves nothing: the
        data disk's snapshot chain is proven the VM's own (see
        TestOwnedSnapshotChains)."""
        boot_base = _file(tmp_path / f'{VM}.qcow2')
        boot_head = _file(tmp_path / f'{VM}.s1')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        data_base = _file(tmp_path / f'{VM}_disk01.qcow2')
        data_head = _file(tmp_path / f'{VM}_disk01.s1')
        t = _Teardown(tmp_path, disks=[boot_head, data_head],
                      records=[_record('disk01', data_base)],
                      chains={str(data_head): [str(data_head),
                                               str(data_base)]})

        t.deprovision([{'name': 'disk01'}])

        assert list(tmp_path.iterdir()) == []
        assert not (boot_base.exists() or memory.exists())
        assert t.warnings == ''


class TestTheOverlaysItsRestoresLeftForLater:
    """A restore leaves the overlay libvirt's revert made of a CD-ROM's ISO
    beside the ISO, recorded for removal (#273): the teardown removes it,
    on the scan its storage was removed by, once nothing uses it."""

    @staticmethod
    def _left(tmp_path):
        isodir = tmp_path / 'image-cache'
        isodir.mkdir()
        iso = _file(isodir / 'nixos.iso', b'the ISO')
        overlay = _file(isodir / 'nixos.1793626526', b'QFI\xfb')
        PendingOverlays().record(VM, [([str(overlay)], str(iso))])
        return iso, overlay

    @staticmethod
    def _removing(t):
        """``LibVirtSession.remove_pending_iso_overlays``, asking which
        files are in use of the *scan* the teardown hands it."""
        def remove(vm, scan=None, gone=False):
            sm = SnapshotManager({})
            with patch.object(sm, '_remove_file',
                              side_effect=lambda p: os.unlink(p) or True):
                sm.remove_pending_iso_overlays(
                    vm, lambda paths: disk_cleanup.FilesInUse(
                        scan()).reasons(paths), gone=gone)
        t.session.remove_pending_iso_overlays.side_effect = remove

    def test_they_go_with_it_on_the_scan_its_storage_was_removed_by(
            self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        iso, overlay = self._left(tmp_path)
        t = _Teardown(tmp_path, disks=[boot], records=[])
        self._removing(t)

        t.deprovision()

        assert not overlay.exists() and iso.read_bytes() == b'the ISO'
        assert PendingOverlays().chains(VM) == []
        t.session.disk_paths_in_use.assert_called_once_with()
        assert t.session.remove_pending_iso_overlays.call_args.kwargs[
            'gone'] is True

    def test_one_another_domain_uses_stays_on_record_and_is_named(
            self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        _iso, overlay = self._left(tmp_path)
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      in_use={str(overlay): OTHER})
        self._removing(t)

        with patch('boxman.providers.libvirt.snapshot.log') as log:
            t.deprovision()

        assert overlay.exists()
        assert [c.layers for c in PendingOverlays().chains(VM)] == [
            [str(overlay)]]
        assert f'domain {OTHER} uses it' in ' '.join(
            str(c.args[0]) for c in log.warning.call_args_list)

    def test_they_go_though_the_storage_removal_raises(self, tmp_path):
        """No later command asks for an undefined VM's records by its
        name: a teardown that fails part-way still removes them."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        _iso, overlay = self._left(tmp_path)
        t = _Teardown(tmp_path, disks=[boot], records=[])
        self._removing(t)

        with patch('boxman.providers.libvirt.vm_teardown.remove_vm_storage',
                   side_effect=OSError(5, 'Input/output error')), \
             pytest.raises(OSError):
            t.deprovision()

        assert not overlay.exists()
        assert PendingOverlays().chains(VM) == []

    def test_a_removal_that_raises_does_not_fail_the_teardown(self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        t.session.remove_pending_iso_overlays.side_effect = RuntimeError(
            'virsh vanished')

        t.deprovision()

        assert not boot.exists()
        assert 'virsh vanished' in t.warnings


class TestOwnedSnapshotChains:
    """A ``data`` disk whose recorded source a snapshot moved behind
    overlays is removed whole — head first — only when the chain is provably
    the VM's own; otherwise it is kept whole and named, as before."""

    def _chain(self, tmp_path, *names):
        """Files ``<vm>_disk01.<name>``, base first; returns them head
        first, the way qemu-img lists a chain."""
        layers = [_file(tmp_path / f'{VM}_disk01.{name}') for name in names]
        return list(reversed(layers))

    def _teardown(self, tmp_path, chain, *, target='vdb', role=ROLE_DATA,
                  **kwargs):
        head, base = chain[0], chain[-1]
        boot = _file(tmp_path / f'{VM}.qcow2')
        return _Teardown(
            tmp_path, disks=[boot, head],
            records=[_record('disk01', base, role=role, target=target)],
            chains=kwargs.pop('chains', {str(head): [str(p) for p in chain]}),
            **kwargs)

    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_a_proven_chain_is_removed_head_first(self, tmp_path,
                                                   monkeypatch, path):
        chain = self._chain(tmp_path, 'qcow2', 's1', 's2')
        order = []
        real = disk_cleanup.remove_if_unchanged

        def recording(p, identity):
            order.append(os.path.basename(p))
            return real(p, identity)

        monkeypatch.setattr(disk_cleanup, 'remove_if_unchanged', recording)
        t = self._teardown(tmp_path, chain)

        getattr(t, path)()

        assert not any(layer.exists() for layer in chain)
        chain_order = [o for o in order if o.startswith(f'{VM}_disk01.')]
        assert chain_order == [f'{VM}_disk01.s2', f'{VM}_disk01.s1',
                               f'{VM}_disk01.qcow2']
        assert t.warnings == ''

    def _assert_kept_whole(self, t, chain):
        for layer in chain:
            assert layer.exists(), layer
        assert str(chain[-1]) in t.warnings

    def test_a_head_attached_elsewhere_than_recorded_keeps_it(self, tmp_path):
        chain = self._chain(tmp_path, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain, target='vdc')

        t.deprovision()

        self._assert_kept_whole(t, chain)

    def test_an_image_below_the_recorded_base_keeps_it(self, tmp_path):
        """boxman creates data disks standalone: a base that itself has a
        backing file is not what boxman made -- even one named like the
        disk, in the same directory."""
        chain = self._chain(tmp_path, 'qcow2', 's1')
        below = _file(tmp_path / f'{VM}_disk01.orig')
        t = self._teardown(
            tmp_path, chain,
            chains={str(chain[0]): [str(p) for p in chain] + [str(below)]})

        t.deprovision()

        self._assert_kept_whole(t, chain)
        assert below.exists()

    def test_a_layer_not_named_for_the_disk_keeps_it(self, tmp_path):
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        foreign = _file(tmp_path / 'somebody.qcow2')
        head = _file(tmp_path / f'{VM}_disk01.s2')
        chain = [head, foreign, base]
        t = self._teardown(tmp_path, chain)

        t.deprovision()

        self._assert_kept_whole(t, chain)

    def test_a_layer_in_another_directory_keeps_it(self, tmp_path):
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        away = _file(tmp_path / 'elsewhere' / f'{VM}_disk01.s1')
        head = _file(tmp_path / f'{VM}_disk01.s2')
        chain = [head, away, base]
        t = self._teardown(tmp_path, chain)

        t.deprovision()

        self._assert_kept_whole(t, chain)

    def test_a_layer_another_domain_uses_keeps_the_whole_chain(
            self, tmp_path):
        chain = self._chain(tmp_path, 'qcow2', 's1', 's2')
        t = self._teardown(tmp_path, chain,
                           in_use={os.path.realpath(chain[1]): OTHER})

        t.deprovision()

        for layer in chain:
            assert layer.exists()
        assert OTHER in t.warnings

    def test_a_chain_outside_every_cluster_workdir_keeps_it(self, tmp_path):
        away = tmp_path / 'elsewhere'
        chain = self._chain(away, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain)

        t.deprovision()

        self._assert_kept_whole(t, chain)

    def test_a_layer_that_is_not_a_regular_file_keeps_it(self, tmp_path):
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        fifo = tmp_path / f'{VM}_disk01.s1'
        os.mkfifo(fifo)
        head = _file(tmp_path / f'{VM}_disk01.s2')
        chain = [head, fifo, base]
        t = self._teardown(tmp_path, chain)

        t.deprovision()

        assert head.exists() and base.exists() and fifo.exists()
        assert str(base) in t.warnings

    def test_a_failed_scan_keeps_the_whole_chain(self, tmp_path):
        chain = self._chain(tmp_path, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain)
        t.session.disk_paths_in_use.return_value = None

        t.deprovision()

        for layer in chain:
            assert layer.exists()
            assert str(layer) in t.warnings

    def test_an_adopted_disk_moved_by_a_snapshot_keeps_it(self, tmp_path):
        chain = self._chain(tmp_path, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain, role=ROLE_ADOPTED)

        t.deprovision()

        self._assert_kept_whole(t, chain)

    def test_an_unreadable_chain_keeps_it(self, tmp_path):
        """``chains=None``: the session could not read them (review, 7)."""
        chain = self._chain(tmp_path, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain, chains=None)
        assert t.session.backing_chains([]) is None

        t.deprovision()

        self._assert_kept_whole(t, chain)

    @pytest.mark.parametrize("layer", [0, -1])
    def test_a_chain_with_a_media_layer_is_kept_whole(self, tmp_path, layer):
        """The head or the base is also a CD-ROM source in one definition
        (review, 2)."""
        chain = self._chain(tmp_path, 'qcow2', 's1')
        t = self._teardown(tmp_path, chain, media=[chain[layer]])

        t.deprovision()

        for kept in chain:
            assert kept.exists()

    def test_a_base_attached_in_the_other_definition_is_kept_under_its_head(
            self, tmp_path):
        """The live definition holds the overlay at vdb, the persistent one
        the recorded base itself: the base must not go while its head is
        kept (review, 6)."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        head = _file(tmp_path / f'{VM}_disk01.s1')
        t = _Teardown(tmp_path, rows=[
            DomblkRow('file', 'disk', 'vda', str(boot)),
            DomblkRow('file', 'disk', 'vdb', str(head)),
            DomblkRow('file', 'disk', 'vdb', str(base))],
            records=[_record('disk01', base)],
            chains={str(boot): [str(boot)],
                    str(head): [str(head), str(base)],
                    str(base): [str(base)]})

        t.deprovision([{'name': 'disk01'}])

        assert head.exists() and base.exists()
        assert str(base) in t.warnings
        assert not boot.exists()

    def test_nothing_left_to_remove_asks_no_host_wide_scan(self, tmp_path):
        """Chain dependencies are settled before the scan of every domain's
        disks, so a teardown whose candidates they all keep never runs it."""
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        head = _file(tmp_path / f'{VM}_disk01.s1')
        t = _Teardown(tmp_path, rows=[
            DomblkRow('file', 'disk', 'vdb', str(head)),
            DomblkRow('file', 'disk', 'vdb', str(base))],
            records=[_record('disk01', base)],
            chains={str(head): [str(head), str(base)],
                    str(base): [str(base)]})

        t.deprovision([{'name': 'disk01'}])

        t.session.disk_paths_in_use.assert_not_called()
        assert head.exists() and base.exists()

    def test_a_shared_base_at_a_separate_target_is_kept(self, tmp_path):
        """The recorded base at vdb, an unrecorded overlay of it at vdc."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        head = _file(tmp_path / f'{VM}_disk01.other')
        t = _Teardown(tmp_path, rows=[
            DomblkRow('file', 'disk', 'vda', str(boot)),
            DomblkRow('file', 'disk', 'vdb', str(base)),
            DomblkRow('file', 'disk', 'vdc', str(head))],
            records=[_record('disk01', base)],
            chains={str(boot): [str(boot)],
                    str(base): [str(base)],
                    str(head): [str(head), str(base)]})

        t.deprovision([{'name': 'disk01'}])

        assert head.exists() and base.exists()
        assert not boot.exists()

    def test_a_symlinked_layer_found_by_qemu_img_keeps_the_chain(
            self, tmp_path):
        """Through the real ``backing_chains`` normalisation: a symlink
        head must stay recognisable as one, not become its target
        (review, 5)."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        base = _file(tmp_path / f'{VM}_disk01.qcow2')
        target = _file(tmp_path / f'{VM}_disk01.real')
        alias = tmp_path / f'{VM}_disk01.s1'
        alias.symlink_to(target)
        answer = json.dumps([
            {"filename": str(alias), "full-backing-filename": str(base)},
            {"filename": str(base)}])
        session = LibVirtSession(config={"provider": {"libvirt": {}}})
        with patch("boxman.providers.libvirt.session.LibVirtCommandBase") as cmd:
            cmd.return_value.execute_shell.side_effect = (
                lambda command, **kw: MagicMock(
                    ok=True,
                    stdout=answer if str(alias) in command
                    else json.dumps({"filename": str(boot)})))
            chains = session.backing_chains([str(boot), str(alias)])
        t = _Teardown(tmp_path, disks=[boot, alias],
                      records=[_record('disk01', base)], chains=chains)

        t.deprovision([{'name': 'disk01'}])

        assert alias.is_symlink()
        assert target.exists() and base.exists()
        assert str(base) in t.warnings

    def test_a_replaced_layer_keeps_it_and_everything_below(self, tmp_path):
        """Removal runs head first, so what is left is never an overlay
        whose backing file is gone."""
        chain = self._chain(tmp_path, 'qcow2', 's1', 's2')
        t = self._teardown(tmp_path, chain)

        def replace_middle(*_args, **_kwargs):
            fresh = tmp_path / 'fresh'
            fresh.write_bytes(b'someone else')
            fresh.replace(chain[1])

        t.session.destroy_vm.side_effect = replace_middle

        t.deprovision()

        assert not chain[0].exists()
        assert chain[1].read_bytes() == b'someone else'
        assert chain[2].exists()
        assert str(chain[2]) in t.warnings


class TestNeverRemoved:
    """#208: what libvirt's --remove-all-storage used to wipe and delete."""

    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_a_cdrom_source_is_never_removed(self, tmp_path, path):
        """Even one named like the VM's boot family, and one in a pooled
        directory of its own."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        named_iso = _file(tmp_path / f'{VM}.iso', b'iso')
        pooled_iso = _file(tmp_path / 'isos' / 'installer.iso', b'iso')
        t = _Teardown(tmp_path, disks=[boot], media=[named_iso, pooled_iso],
                      records=[])

        getattr(t, path)()

        assert named_iso.read_bytes() == b'iso'
        assert pooled_iso.read_bytes() == b'iso'
        assert not boot.exists()
        assert str(named_iso) in t.warnings

    def test_an_adopted_recorded_disk_survives_deprovision(self, tmp_path):
        """Declared in conf.yml and named as boxman names it, but attached
        attach_only: boxman did not create it."""
        adopted = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[adopted],
                      records=[_record('disk01', adopted, ROLE_ADOPTED)])

        t.deprovision([{'name': 'disk01'}])

        assert adopted.exists()
        assert str(adopted) in t.warnings

    def test_a_disk_another_domain_uses_directly_is_kept(self, tmp_path):
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[data],
                      records=[_record('disk01', data)],
                      in_use={str(data): OTHER})

        t.deprovision([{'name': 'disk01'}])

        assert data.exists()
        assert OTHER in t.warnings

    def test_a_boot_disk_another_domain_backs_onto_is_kept(self, tmp_path):
        """disk_paths_in_use maps backing files too: an overlay of another
        domain built on this VM's boot disk."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      in_use={str(boot): OTHER})

        t.deprovision()

        assert boot.exists()
        assert not memory.exists()
        assert OTHER in t.warnings

    def test_a_boot_named_file_outside_every_cluster_workdir_is_kept(
            self, tmp_path):
        """update takes the VM's disk directories from libvirt, which can
        name one outside every cluster workdir (#212+#208 review, 1)."""
        workdir = tmp_path / 'cluster'
        workdir.mkdir()
        outside = _file(tmp_path / 'external' / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[outside], records=[])

        t.update_remove()

        assert outside.exists()
        assert str(outside) in t.warnings

    def test_a_recorded_data_disk_that_is_also_media_is_kept(self, tmp_path):
        """One definition attaches it as a disk, the other as a CD-ROM: the
        media exclusion holds on every removal route (review, 2)."""
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, rows=[
            DomblkRow('file', 'disk', 'vdb', str(data)),
            DomblkRow('file', 'cdrom', 'sda', str(data))],
            records=[_record('disk01', data)])

        t.deprovision([{'name': 'disk01'}])

        assert data.exists()
        assert str(data) in t.warnings

    def test_a_retried_deprovision_keeps_an_adopted_disk(self, tmp_path):
        """The first pass keeps it and undefines the domain; the retry finds
        the domain gone -- and its record with it. Gone is not "no record":
        the legacy by-name rule must not take it (review, 4)."""
        adopted = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[adopted],
                      records=[_record('disk01', adopted, ROLE_ADOPTED)])

        t.deprovision([{'name': 'disk01'}])
        assert adopted.exists()

        t.session.vm_storage_devices.return_value = None
        t.session.confirm_vm_absent.return_value = True
        t.mgr.logger.reset_mock()

        t.deprovision([{'name': 'disk01'}])

        assert adopted.exists()
        assert str(adopted) in t.warnings
        t.session.vm_disk_records.assert_called_once()

    def test_a_symlink_under_the_vms_names_is_kept(self, tmp_path):
        """boxman never creates one; unlinking it would report a disk as
        removed while its data lives on elsewhere."""
        target = _file(tmp_path / 'elsewhere' / 'image.qcow2')
        link = tmp_path / f'{VM}.qcow2'
        link.symlink_to(target)
        t = _Teardown(tmp_path, disks=[link], records=[])

        t.deprovision()

        assert link.is_symlink() and target.exists()
        assert str(link) in t.warnings

    def test_a_boot_base_another_domain_uses_keeps_its_overlay_too(
            self, tmp_path):
        """A chain goes as a whole or not at all: the overlay stays on its
        kept base rather than going on its own."""
        base = _file(tmp_path / f'{VM}.qcow2')
        head = _file(tmp_path / f'{VM}.s1')
        t = _Teardown(tmp_path, disks=[head], records=[],
                      chains={str(head): [str(head), str(base)]},
                      in_use={str(base): OTHER})

        t.deprovision()

        assert base.exists() and head.exists()
        assert OTHER in t.warnings

    def test_a_chain_that_goes_through_a_symlink_is_kept(self, tmp_path):
        """qemu-img names the backing layer by a symlink to the boot base:
        resolved, every layer looks removable, so the check runs on the
        name qemu-img gave (#212+#208 review, 5)."""
        base = _file(tmp_path / f'{VM}.qcow2')
        head = _file(tmp_path / f'{VM}.s1')
        link = tmp_path / 'base-link.qcow2'
        link.symlink_to(base)
        t = _Teardown(tmp_path, disks=[head], records=[],
                      chains={str(head): [str(head), str(link)]})

        t.deprovision()

        assert head.exists() and base.exists() and link.is_symlink()
        assert 'symlink' in t.warnings

    def test_a_failed_scan_keeps_every_candidate_and_names_each(
            self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[boot, data],
                      records=[_record('disk01', data)])
        t.session.disk_paths_in_use.return_value = None

        t.deprovision([{'name': 'disk01'}])

        for kept in (boot, memory, data):
            assert kept.exists()
            assert str(kept) in t.warnings
        t.session.refresh_pools_holding.assert_not_called()


class TestLegacyDomains:
    """USER DECISION: a domain with no ownership record at all."""

    def test_deprovision_removes_its_declared_disks_by_name(self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        qcow = _file(tmp_path / f'{VM}_disk01.qcow2')
        raw = _file(tmp_path / f'{VM}_logs.raw')
        undeclared = _file(tmp_path / f'{VM}_extra.qcow2')
        t = _Teardown(tmp_path, disks=[boot, qcow, raw, undeclared],
                      records=None)

        t.deprovision([{'name': 'disk01'},
                       {'name': 'logs', 'driver': {'type': 'raw'}}])

        assert not boot.exists() and not qcow.exists() and not raw.exists()
        # attached but not declared: nothing names it as this VM's
        assert undeclared.exists()
        assert str(undeclared) in t.warnings

    def test_update_keeps_the_extra_disks_of_a_vm_gone_from_the_config(
            self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[boot, data], records=None)

        t.update_remove()

        assert not boot.exists()
        assert data.exists()
        assert str(data) in t.warnings

    def test_unreadable_records_are_not_taken_for_no_records(self, tmp_path):
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[data],
                      records_error=ProvisionError("could not parse it"))

        t.deprovision([{'name': 'disk01'}])

        assert data.exists()
        assert 'could not be read' in t.warnings

    def test_a_declared_disk_another_domain_uses_is_kept(self, tmp_path):
        data = _file(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[data], records=None,
                      in_use={str(data): OTHER})

        t.deprovision([{'name': 'disk01'}])

        assert data.exists()
        assert OTHER in t.warnings

    def test_a_declared_disk_that_is_a_cdrom_source_is_kept(self, tmp_path):
        iso = _file(tmp_path / f'{VM}_disk01.qcow2', b'iso')
        t = _Teardown(tmp_path, media=[iso], records=None)

        t.deprovision([{'name': 'disk01'}])

        assert iso.read_bytes() == b'iso'


def _qcow2(path):
    """A file that starts like a qcow2 image."""
    return _file(path, b'QFI\xfb' + b'\0' * 60)


def _inventories(root):
    """Every teardown inventory saved under *root*."""
    return sorted(root.rglob('.boxman-teardown-*.json'))


def _saved(tmp_path):
    return tmp_path / f'.boxman-teardown-{VM}.json'


class TestRetriedTeardown:
    """A teardown interrupted after the undefine, retried: the domain, its
    devices and its ownership record are gone (#208 review round 2, 1)."""

    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_a_cdrom_under_the_vms_names_survives_a_retry(self, tmp_path,
                                                          path):
        """``<vm>.install.iso`` is a CD-ROM source; the first pass keeps it,
        and the retry — with no devices to read — must keep it too."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        iso = _file(tmp_path / f'{VM}.install.iso', b'iso')
        t = _Teardown(tmp_path, disks=[boot], media=[iso], records=[])

        getattr(t, path)()
        assert not boot.exists() and iso.exists()

        t.session.vm_storage_devices.return_value = None
        t.session.confirm_vm_absent.return_value = True
        t.mgr.logger.reset_mock()

        getattr(t, path)()

        assert iso.read_bytes() == b'iso'
        assert str(iso) in t.warnings

    def test_a_retry_decides_with_the_saved_inventory(self, tmp_path):
        """The first pass kept a recorded data disk another domain was
        using; once that domain lets go, the retry removes it by the saved
        record — without one, a gone domain's extra disks are kept."""
        data = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[data],
                      records=[_record('disk01', data)],
                      in_use={str(data): OTHER})

        t.deprovision([{'name': 'disk01'}])
        assert data.exists() and _saved(tmp_path).exists()

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()

        t.deprovision([{'name': 'disk01'}])

        assert not data.exists()
        assert not _saved(tmp_path).exists()
        assert t.warnings == ''

    def test_a_saved_file_replaced_since_is_kept(self, tmp_path):
        """The saved identities still guard every unlink."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        data = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        t = _Teardown(tmp_path, disks=[boot, data],
                      records=[_record('disk01', data)],
                      in_use={str(data): OTHER})
        t.deprovision([{'name': 'disk01'}])

        fresh = tmp_path / 'fresh'
        fresh.write_bytes(b'someone else')
        fresh.replace(data)
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        t.deprovision([{'name': 'disk01'}])

        assert data.read_bytes() == b'someone else'
        assert _saved(tmp_path).exists()

    def test_without_a_saved_inventory_only_boxman_artifacts_go(
            self, tmp_path):
        """A failed provision's leftovers, or a manual undefine: qcow2
        images (told by their magic) and memory files are removed by name;
        anything else under the VM's names, and every extra disk, stays."""
        removed = [_qcow2(tmp_path / f'{VM}.qcow2'),
                   _qcow2(tmp_path / f'{VM}.s1'),
                   _file(tmp_path / f'{VM}_snapshot_s1.raw'),
                   _file(tmp_path / f'{VM}_snapshot_s2.raw.zst')]
        kept = [_file(tmp_path / f'{VM}.install.iso', b'iso'),
                _file(tmp_path / f'{VM}.notes.qcow2', b'not really'),
                _file(tmp_path / f'{VM}_snapshot_s1.xml'),
                _qcow2(tmp_path / f'{VM}_disk01.qcow2')]
        t = _Teardown(tmp_path, records=[])
        t.session.vm_storage_devices.return_value = None
        t.session.confirm_vm_absent.return_value = True

        t.deprovision([{'name': 'disk01'}])

        for path in removed:
            assert not path.exists(), path
        for path in kept:
            assert path.exists(), path
            assert str(path) in t.warnings
        t.session.vm_disk_records.assert_not_called()

    def test_without_a_saved_inventory_in_use_files_stay(self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, records=[], in_use={str(boot): OTHER})
        t.session.vm_storage_devices.return_value = None

        t.deprovision()

        assert boot.exists()

    # -- #208 review round 3 -----------------------------------------------

    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_a_retry_finds_an_inventory_saved_beside_a_boot_disk_elsewhere(
            self, tmp_path, path):
        """The boot disk lives outside the configured workdir, so the first
        pass saves the inventory beside it, there; the retry must still
        decide with it and keep the qcow2 CD-ROM under the VM's names in
        the workdir, which the no-inventory fallback would take for one of
        boxman's images (round 3, 1)."""
        workdir = tmp_path / 'work'
        elsewhere = tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])

        getattr(t, path)()
        assert boot.exists() and cdrom.exists()
        assert _saved(elsewhere).exists() and not _saved(workdir).exists()

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()

        getattr(t, path)()

        assert cdrom.exists()
        if path == "deprovision":
            # searched by name in the workdir, and kept as the media it is
            # (update searches only where the attached disks were)
            assert (f'left {cdrom} in place because it is a CD-ROM'
                    in t.warnings)
        assert _saved(elsewhere).exists()

    def test_a_retry_finishes_a_chain_whose_head_was_removed(self, tmp_path):
        """Heads go first; a teardown interrupted after removing the head
        of the boot chain, retried, removes the rest (round 3, 2)."""
        base = _qcow2(tmp_path / f'{VM}.qcow2')
        head = _qcow2(tmp_path / f'{VM}.s1')
        t = _Teardown(tmp_path, disks=[head], records=[])
        t.session.backing_chains.side_effect = _live({head: [head, base]})

        self._interrupt_at(t, base)
        assert not head.exists() and base.exists()
        assert _saved(tmp_path).exists()

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert not base.exists()
        assert not _saved(tmp_path).exists()
        assert t.warnings == ''

    def test_a_retry_finishes_a_data_disk_chain_whose_head_was_removed(
            self, tmp_path):
        """The same for a recorded data disk an external snapshot moved
        behind an overlay: the saved record and chain still prove the base
        the VM's own once its overlay is gone (round 3, 2)."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        base = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        head = _qcow2(tmp_path / f'{VM}_disk01.s1')
        t = _Teardown(tmp_path, disks=[boot, head],
                      records=[_record('disk01', base)])
        t.session.backing_chains.side_effect = _live({head: [head, base]})

        self._interrupt_at(t, base, config_disks=[{'name': 'disk01'}])
        assert not (boot.exists() or head.exists()) and base.exists()

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision([{'name': 'disk01'}])

        assert not base.exists()
        assert not _saved(tmp_path).exists()
        assert t.warnings == ''

    def test_what_is_left_of_a_chain_that_cannot_be_read_is_kept(
            self, tmp_path):
        """The rest of an interrupted chain is read again too, and failing
        to read it keeps everything."""
        base = _qcow2(tmp_path / f'{VM}.qcow2')
        head = _qcow2(tmp_path / f'{VM}.s1')
        t = _Teardown(tmp_path, disks=[head], records=[])
        t.session.backing_chains.side_effect = _live({head: [head, base]})
        self._interrupt_at(t, base)

        t.session.vm_storage_devices.return_value = None
        t.session.backing_chains.side_effect = _live(
            {base: [base, tmp_path / 'gone.qcow2']})
        t.deprovision()

        assert base.exists()
        assert _saved(tmp_path).exists()
        assert 'backing chains of the vm' in t.warnings

    def test_a_layer_replaced_since_still_keeps_what_is_below_it(
            self, tmp_path):
        """What survives of an interrupted chain keeps its identity
        checks: a middle layer replaced since keeps itself and the base."""
        base = _qcow2(tmp_path / f'{VM}.qcow2')
        middle = _qcow2(tmp_path / f'{VM}.s1')
        head = _qcow2(tmp_path / f'{VM}.s2')
        t = _Teardown(tmp_path, disks=[head], records=[])
        t.session.backing_chains.side_effect = _live(
            {head: [head, middle, base], middle: [middle, base]})

        self._interrupt_at(t, middle)
        assert not head.exists()
        fresh = tmp_path / 'fresh'
        fresh.write_bytes(b'QFI\xfb someone else')
        fresh.replace(middle)

        t.session.vm_storage_devices.return_value = None
        t.deprovision()

        assert middle.read_bytes() == b'QFI\xfb someone else'
        assert base.exists()
        assert _saved(tmp_path).exists()

    @staticmethod
    def _interrupt_at(t, stop, config_disks=()):
        """Run *t*'s deprovision with the removal of *stop* failing, as an
        interruption would leave it."""
        remove = disk_cleanup.remove_if_unchanged

        def interrupted(path, identity):
            if path == str(stop):
                raise OSError(5, 'Input/output error')
            return remove(path, identity)

        with patch.object(disk_cleanup, 'remove_if_unchanged',
                          side_effect=interrupted), \
                pytest.raises(OSError, match='Input/output error'):
            t.deprovision(list(config_disks))


class TestSavedInventoryLifecycle:

    def test_saved_before_the_undefine_and_removed_when_nothing_is_kept(
            self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        seen = []
        t.session.destroy_vm.side_effect = (
            lambda *a, **k: seen.append(_saved(tmp_path).exists()))

        t.deprovision()

        assert seen and all(seen)
        assert not _saved(tmp_path).exists()
        assert not boot.exists()

    def test_kept_while_it_protects_a_kept_file(self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        iso = _file(tmp_path / f'{VM}.install.iso', b'iso')
        t = _Teardown(tmp_path, disks=[boot], media=[iso], records=[])

        t.deprovision()

        saved = json.loads(_saved(tmp_path).read_text())
        assert saved['vm_name'] == VM
        assert saved['media_sources'] == [str(iso)]

    def test_a_capture_of_an_existing_domain_overwrites_it(self, tmp_path):
        _saved(tmp_path).write_text('{"stale": true}')
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])

        t.deprovision()

        assert not boot.exists()
        assert not _saved(tmp_path).exists()

    def test_an_unreadable_saved_inventory_keeps_everything(self, tmp_path):
        _saved(tmp_path).write_text('{"version": 1, "vm_na')
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, records=[])
        t.session.vm_storage_devices.return_value = None

        with pytest.raises(ProvisionError, match='could not be read'):
            t.deprovision()

        assert boot.exists()

    @pytest.mark.parametrize("layout", [
        "a list", "a string", "version true", "present records missing",
        "a record of numbers", "a record short of a field",
        "disk sources a string", "a chain a string",
        "identities of booleans", "an identity of three",
        "targets of lists", "boot family of numbers",
        "memory images a list", "memory images of numbers",
        "overlays a list", "overlays of strings", "overlay chains a list",
        "overlay chains changed a list",
    ])
    def test_a_malformed_saved_inventory_keeps_everything(self, tmp_path,
                                                          layout):
        """Well-formed JSON of the wrong shape is as unreadable as a
        truncated file (round 3, 5)."""
        data = _malformed(tmp_path, layout)
        _saved(tmp_path).write_text(json.dumps(data))
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, records=[])
        t.session.vm_storage_devices.return_value = None

        with pytest.raises(ProvisionError, match='could not be read'):
            t.deprovision()

        assert boot.exists()
        t.session.destroy_vm.assert_not_called()

    def test_a_saved_inventory_that_is_a_symlink_keeps_everything(
            self, tmp_path):
        """boxman saves its inventory as a file of its own: one that names
        another file is not that, and a retry saving through it would
        replace the link and leave the file it names as it was."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      in_use={str(boot): OTHER})
        t.deprovision()
        elsewhere = tmp_path / 'elsewhere' / 'inventory.json'
        elsewhere.parent.mkdir()
        _saved(tmp_path).rename(elsewhere)
        os.symlink(elsewhere, _saved(tmp_path))
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        with pytest.raises(ProvisionError, match='symbolic link'):
            t.deprovision()

        assert boot.exists()

    def test_a_saved_inventory_with_another_name_keeps_everything(
            self, tmp_path):
        """A retry's save puts a new file under the one name it loaded: a
        hard link left under another name stays as it was, for a search
        without the locator to find."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      in_use={str(boot): OTHER})
        t.deprovision()
        (tmp_path / 'elsewhere').mkdir()
        os.link(_saved(tmp_path), tmp_path / 'elsewhere' / 'inventory.json')
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        with pytest.raises(ProvisionError, match='hard link'):
            t.deprovision()

        assert boot.exists()

    def test_a_saved_inventory_mounted_from_elsewhere_keeps_everything(
            self, tmp_path):
        """A file bind-mounted there stays the file it was when a retry
        saves under another name of it."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      in_use={str(boot): OTHER})
        t.deprovision()
        mountinfo = tmp_path / 'mountinfo'
        mountinfo.write_text(
            "22 1 253:0 / / rw,relatime shared:1 - xfs /dev/vda1 rw\n"
            f"97 22 253:0 /elsewhere/inventory.json "
            f"{os.path.realpath(_saved(tmp_path))} rw,relatime shared:1 "
            "- xfs /dev/vda1 rw\n")
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        with patch.object(disk_cleanup, 'MOUNTINFO', str(mountinfo)), \
                pytest.raises(ProvisionError, match='mounted'):
            t.deprovision()

        assert boot.exists()

    @pytest.mark.parametrize("spelled, path", [
        ("/srv/images/inv.json", "/srv/images/inv.json"),
        (r"/srv/my\040images/inv.json", "/srv/my images/inv.json"),
        (r"/srv/tab\011and\134back/inv.json", "/srv/tab\tand\\back/inv.json"),
    ], ids=["plain", "space", "tab and backslash"])
    def test_mount_points_are_read_as_the_kernel_escapes_them(
            self, tmp_path, spelled, path):
        mountinfo = tmp_path / 'mountinfo'
        mountinfo.write_text(
            f"97 22 253:0 /x {spelled} rw shared:1 - xfs /dev/vda1 rw\n")

        assert fs_safety.mount_points(str(mountinfo)) == {path}

    @pytest.mark.parametrize("sep", ["\r", "\x0b", "\x0c", "\x1c", "\x85",
                                     "\u2028"])
    def test_only_a_line_feed_ends_a_mount_point(self, tmp_path, sep):
        # the kernel escapes a space, a tab, a line feed and a backslash
        # in a mount point and leaves every other character as it is
        mountinfo = tmp_path / 'mountinfo'
        mountinfo.write_bytes(
            f"97 22 253:0 /x /srv/inv.json{sep}-extra rw shared:1 - xfs "
            f"/dev/vda1 rw\n".encode())

        assert fs_safety.mount_points(str(mountinfo)) == {
            f"/srv/inv.json{sep}-extra"}

    def test_no_mount_table_refuses_nothing(self, tmp_path):
        assert fs_safety.mount_points(str(tmp_path / 'missing')) is None

    def test_an_inventory_saved_for_another_vm_is_refused(self, tmp_path):
        path = disk_cleanup.save_teardown_inventory(disk_cleanup.StorageInventory(
            vm_name=OTHER, disk_sources=[], media_sources=[], records=[],
            records_state='present', chains={}, boot_family=[],
            legacy_disks=None), str(tmp_path))
        (tmp_path / os.path.basename(path)).replace(_saved(tmp_path))
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, records=[])
        t.session.vm_storage_devices.return_value = None

        with pytest.raises(ProvisionError, match='could not be read'):
            t.deprovision()

        assert boot.exists()

    def test_a_domain_whose_inventory_cannot_be_saved_stays_defined(
            self, tmp_path, monkeypatch):
        def refuse(*_args, **_kwargs):
            raise PermissionError(13, 'Permission denied')

        monkeypatch.setattr(
            'boxman.providers.libvirt.vm_teardown.save_teardown_inventory', refuse)
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])

        with pytest.raises(ProvisionError, match='could not save'):
            t.deprovision()

        t.session.destroy_vm.assert_not_called()
        assert boot.exists()


class TestMediaChains:
    """A qcow2 CD-ROM built on a file the vm also attaches as a recorded
    data disk (#208 review round 2, 2)."""

    def test_the_base_of_a_media_head_is_kept(self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        data = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        media = _qcow2(tmp_path / 'isos' / 'media.qcow2')
        t = _Teardown(tmp_path, disks=[boot, data], media=[media],
                      records=[_record('disk01', data)],
                      chains={str(boot): [str(boot)],
                              str(data): [str(data)],
                              str(media): [str(media), str(data)]})

        t.deprovision([{'name': 'disk01'}])

        assert media.exists() and data.exists()
        assert not boot.exists()
        # protected as a layer of the media, before it could be admitted
        assert f'left {data} in place because it backs a CD-ROM' in t.warnings
        # the media source's chain was asked for, not just the disks'
        asked = t.session.backing_chains.call_args.args[0]
        assert str(media) in asked

    # -- #208 review round 3, 4 ----------------------------------------------

    @needs_qemu_img
    @pytest.mark.parametrize("missing", ["cdrom", "disk"])
    def test_a_source_gone_from_the_host_does_not_keep_the_boot_disk(
            self, tmp_path, missing):
        """A seed ISO still attached after it was deleted -- tolerated
        everywhere else -- has no chain, so nothing to protect: the boot
        disk is reclaimed. So is a recorded extra disk deleted by hand."""
        boot = _image(tmp_path / f'{VM}.qcow2')
        if missing == "cdrom":
            gone = tmp_path / 'seed.iso'
            t = _Teardown(tmp_path, disks=[boot], media=[gone], records=[])
        else:
            gone = tmp_path / f'{VM}_disk01.qcow2'
            t = _Teardown(tmp_path, disks=[boot, gone],
                          records=[_record('disk01', gone)])
        _production_chains(t)

        t.deprovision()

        assert not boot.exists()
        assert not _saved(tmp_path).exists()
        assert t.warnings == ''

    @needs_qemu_img
    def test_an_existing_media_image_that_cannot_be_read_keeps_it(
            self, tmp_path):
        """Absence is not a read error: an existing image qemu-img cannot
        read still keeps everything."""
        if os.geteuid() == 0:
            pytest.skip('root reads a mode-000 file')
        boot = _image(tmp_path / f'{VM}.qcow2')
        media = _image(tmp_path / 'isos' / 'media.qcow2')
        media.chmod(0)
        t = _Teardown(tmp_path, disks=[boot], media=[media], records=[])
        _production_chains(t)

        t.deprovision()

        assert boot.exists()
        assert 'backing chains of the vm' in t.warnings


@needs_qemu_img
class TestStaleSavedDependencies:
    """A saved inventory keeps the provenance a retry can no longer read
    -- records, roles, targets, identities -- not the dependencies: a file
    it left in place can be rebased since, in place, on the same inode
    (#208 review round 3, 3)."""

    @pytest.mark.parametrize("kept", ["media", "adopted disk"])
    def test_a_kept_image_rebased_onto_a_kept_data_disk_keeps_it(
            self, tmp_path, kept):
        boot = _image(tmp_path / f'{VM}.qcow2')
        data = _image(tmp_path / f'{VM}_disk01.qcow2')
        records = [_record('disk01', data)]
        if kept == "media":
            head = _image(tmp_path / 'isos' / 'media.qcow2')
            t = _Teardown(tmp_path, disks=[boot, data], media=[head],
                          records=records, in_use={str(data): OTHER})
        else:
            head = _image(tmp_path / 'shared' / 'adopted.qcow2')
            records.append(_record('shared', head, role=ROLE_ADOPTED,
                                   target='vdc'))
            t = _Teardown(tmp_path, disks=[boot, data, head],
                          records=records, in_use={str(data): OTHER})
        _production_chains(t)

        t.deprovision([{'name': 'disk01'}])
        assert data.exists() and head.exists() and not boot.exists()

        before = fs_safety.file_identities([str(head), str(data)])
        subprocess.run(['qemu-img', 'rebase', '-u', '-F', 'qcow2', '-b',
                        str(data), str(head)], check=True)
        assert fs_safety.file_identities([str(head), str(data)]) == before

        # the other domain lets go; the retry must see what the kept image
        # depends on now, not what it depended on when it was saved
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()
        t.deprovision([{'name': 'disk01'}])

        assert data.exists()
        assert str(data) in t.warnings
        chain = subprocess.run(
            ['qemu-img', 'info', '--backing-chain', '--output=json', '-U',
             str(head)], check=True, capture_output=True, text=True)
        assert [image['filename'] for image in json.loads(chain.stdout)] == [
            str(head), str(data)]

    def test_a_chain_that_cannot_be_read_now_keeps_everything(
            self, tmp_path):
        """The re-read fails closed: a kept image whose chain cannot be
        read any more keeps every candidate."""
        if os.geteuid() == 0:
            pytest.skip('root reads a mode-000 file')
        boot = _image(tmp_path / f'{VM}.qcow2')
        data = _image(tmp_path / f'{VM}_disk01.qcow2')
        media = _image(tmp_path / 'isos' / 'media.qcow2')
        t = _Teardown(tmp_path, disks=[boot, data], media=[media],
                      records=[_record('disk01', data)],
                      in_use={str(data): OTHER})
        _production_chains(t)
        t.deprovision([{'name': 'disk01'}])

        media.chmod(0)
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision([{'name': 'disk01'}])

        assert data.exists()


def _locator():
    return disk_cleanup.teardown_locator_path(
        config_cache.teardown_locator_dir(), VM)


class TestTeardownLocator:
    """Where the inventory was saved is recorded under boxman's per-user
    state dir, keyed by the full vm name, so a retry finds it wherever the
    boot disk was; a locator that leads nowhere readable fails the retry
    closed, never falling back (#208 review round 3, 1)."""

    def test_it_lives_under_the_per_user_cache_dir(self, tmp_path,
                                                   monkeypatch):
        monkeypatch.setattr(config_cache, 'DEFAULT_CACHE_DIR',
                            str(tmp_path / 'cache'))
        assert _locator() == str(tmp_path / 'cache' / 'teardown'
                                 / f'{VM}.json')

    def test_written_before_the_undefine_and_removed_with_the_inventory(
            self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        seen = []
        t.session.destroy_vm.side_effect = (
            lambda *a, **k: seen.append(json.loads(open(_locator()).read())))

        t.deprovision()

        assert seen and seen[0] == {'version': 1, 'vm_name': VM,
                                    'inventory': str(_saved(tmp_path))}
        assert not os.path.lexists(_locator())
        assert not _saved(tmp_path).exists() and not boot.exists()

    def _first_pass_keeps_media(self, tmp_path):
        """A deprovision that keeps a qcow2 CD-ROM under the VM's names --
        what the no-inventory fallback would take for a boot image --
        leaving the inventory and its locator behind; then the domain is
        gone."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        cdrom = _qcow2(tmp_path / f'{VM}.cd.qcow2')
        t = _Teardown(tmp_path, disks=[boot], media=[cdrom], records=[])
        t.deprovision()
        assert cdrom.exists() and not boot.exists()
        assert json.loads(open(_locator()).read())['inventory'] == str(
            _saved(tmp_path))
        t.session.vm_storage_devices.return_value = None
        t.session.destroy_vm.reset_mock()
        return t, cdrom

    def test_kept_with_the_inventory_while_it_protects_a_kept_file(
            self, tmp_path):
        t, cdrom = self._first_pass_keeps_media(tmp_path)

        t.deprovision()

        assert cdrom.exists()
        assert os.path.lexists(_locator()) and _saved(tmp_path).exists()

    def test_an_inventory_it_names_that_is_missing_fails_closed(
            self, tmp_path):
        t, cdrom = self._first_pass_keeps_media(tmp_path)
        _saved(tmp_path).unlink()

        with pytest.raises(ProvisionError, match='which is missing') as exc:
            t.deprovision()

        assert _locator() in str(exc.value)
        assert str(_saved(tmp_path)) in str(exc.value)
        assert cdrom.exists()
        t.session.destroy_vm.assert_not_called()

    def test_an_inventory_it_names_that_cannot_be_read_fails_closed(
            self, tmp_path):
        t, cdrom = self._first_pass_keeps_media(tmp_path)
        _saved(tmp_path).write_text('[]')

        with pytest.raises(ProvisionError, match='could not be read') as exc:
            t.deprovision()

        assert _locator() in str(exc.value)
        assert str(_saved(tmp_path)) in str(exc.value)
        assert cdrom.exists()
        t.session.destroy_vm.assert_not_called()

    @pytest.mark.parametrize("content", [
        '[]', '{"version": 1, "vm_na',
        # each of these is refused on one count alone; '@saved@' is the
        # real inventory, which it would otherwise lead to
        json.dumps({'version': 2, 'vm_name': VM, 'inventory': '@saved@'}),
        json.dumps({'version': True, 'vm_name': VM, 'inventory': '@saved@'}),
        json.dumps({'version': 1, 'vm_name': OTHER, 'inventory': '@saved@'}),
        json.dumps({'version': 1, 'vm_name': VM,
                    'inventory': f'.boxman-teardown-{VM}.json'}),
        json.dumps({'version': 1, 'vm_name': VM, 'inventory': '/etc/passwd'}),
    ])
    def test_a_locator_that_cannot_be_read_fails_closed(self, tmp_path,
                                                        content):
        t, cdrom = self._first_pass_keeps_media(tmp_path)
        with open(_locator(), 'w') as fh:
            fh.write(content.replace('@saved@', str(_saved(tmp_path))))

        with pytest.raises(ProvisionError, match='could not be read') as exc:
            t.deprovision()

        assert _locator() in str(exc.value)
        assert cdrom.exists()
        t.session.destroy_vm.assert_not_called()

    def test_it_is_consulted_before_the_workdir(self, tmp_path):
        """With a locator, a file at the inventory's name in the searched
        directories is never read in its place."""
        workdir = tmp_path / 'work'
        elsewhere = tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        t.deprovision()
        _saved(workdir).write_text('not an inventory')
        t.session.vm_storage_devices.return_value = None

        t.deprovision()

        assert cdrom.exists()

    def test_without_it_the_inventory_beside_the_boot_disk_still_counts(
            self, tmp_path):
        """boxman's state dir cleared: the retry still finds the inventory
        in the directories it searches, and keeps the media."""
        t, cdrom = self._first_pass_keeps_media(tmp_path)
        os.remove(_locator())

        t.deprovision()

        assert cdrom.exists()
        assert _saved(tmp_path).exists()

    def test_a_locator_naming_another_file_never_gets_it_removed(
            self, tmp_path):
        """What a locator names is removed once superseded — so only a file
        named as the vm's teardown inventory is ever taken from one."""
        victim = _file(tmp_path / 'elsewhere' / 'precious.json', b'{}')
        os.makedirs(os.path.dirname(_locator()))
        with open(_locator(), 'w') as fh:
            json.dump({'version': 1, 'vm_name': VM,
                       'inventory': str(victim)}, fh)
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])

        t.deprovision()

        assert victim.read_bytes() == b'{}'
        assert not boot.exists()
        assert not os.path.lexists(_locator())

    def test_destroy_retires_only_the_locators_whose_inventory_is_gone(
            self, tmp_path):
        """``destroy`` removes the workspace a kept inventory was saved in;
        its locator would then fail every later teardown of the VM closed.
        A locator whose inventory survives (saved outside the workspace)
        still protects, and stays."""
        mgr = make_bare_manager(
            {'project': 'demo',
             'clusters': {'cluster_1': {'workdir': str(tmp_path / 'w'),
                                        'vms': {'web': {}, 'db': {}}}}})
        gone = tmp_path / 'w' / f'.boxman-teardown-{VM}.json'
        kept = _file(tmp_path / 'outside' / f'.boxman-teardown-{OTHER}.json',
                     b'{}')
        other = disk_cleanup.teardown_locator_path(
            config_cache.teardown_locator_dir(), OTHER)
        disk_cleanup.save_teardown_locator(_locator(), VM, str(gone))
        disk_cleanup.save_teardown_locator(other, OTHER, str(kept))

        mgr._retire_stale_teardown_locators()

        assert not os.path.lexists(_locator())
        assert os.path.lexists(other) and kept.exists()

    def test_destroy_retires_a_stale_locator_after_the_vms_that_have_none_to_retire(
            self, tmp_path):
        """Each VM is looked at, whatever the one before it had: no locator,
        or one that stays."""
        mgr = make_bare_manager(
            {'project': 'demo',
             'clusters': {'cluster_1': {'workdir': str(tmp_path / 'w'),
                                        'vms': {'new': {}, 'db': {}, 'web': {}}}}})
        kept = _file(tmp_path / 'outside' / f'.boxman-teardown-{OTHER}.json',
                     b'{}')
        other = disk_cleanup.teardown_locator_path(
            config_cache.teardown_locator_dir(), OTHER)
        disk_cleanup.save_teardown_locator(other, OTHER, str(kept))
        disk_cleanup.save_teardown_locator(
            _locator(), VM, str(tmp_path / 'w' / f'.boxman-teardown-{VM}.json'))

        mgr._retire_stale_teardown_locators()

        assert os.path.lexists(other)
        assert not os.path.lexists(_locator())

    # -- #208 review round 4, 1: only "not there" is absence ---------------

    @unless_root
    def test_a_locator_that_cannot_be_looked_up_fails_the_retry_closed(
            self, tmp_path):
        """Codex's reproduction: the locator's directory cannot be searched,
        which is not "no locator" -- falling back deleted the VM-named
        qcow2 CD-ROM the inventory protects."""
        workdir, elsewhere = tmp_path / 'work', tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        t.deprovision()
        t.session.vm_storage_devices.return_value = None
        t.session.destroy_vm.reset_mock()
        locators = os.path.dirname(_locator())
        os.chmod(locators, 0)
        try:
            with pytest.raises(ProvisionError,
                               match='could not be looked up') as exc:
                t.deprovision()
        finally:
            os.chmod(locators, 0o700)

        assert _locator() in str(exc.value)
        assert cdrom.exists() and boot.exists()
        assert _saved(elsewhere).exists() and os.path.lexists(_locator())
        t.session.destroy_vm.assert_not_called()

    @unless_root
    def test_an_inventory_it_names_that_cannot_be_looked_up_fails_closed(
            self, tmp_path):
        workdir, elsewhere = tmp_path / 'work', tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        t.deprovision()
        t.session.vm_storage_devices.return_value = None
        elsewhere.chmod(0)
        try:
            with pytest.raises(ProvisionError,
                               match='could not be looked up') as exc:
                t.deprovision()
        finally:
            elsewhere.chmod(0o700)

        assert _locator() in str(exc.value)
        assert str(_saved(elsewhere)) in str(exc.value)
        assert cdrom.exists() and _saved(elsewhere).exists()

    @unless_root
    def test_a_searched_directory_that_cannot_be_looked_up_fails_closed(
            self, tmp_path):
        """No locator (state dir cleared): an inventory beside the boot disk
        that cannot be looked up is not skipped for the fallback."""
        workdir = tmp_path / 'w'
        t, cdrom = self._first_pass_keeps_media(workdir)
        os.remove(_locator())
        workdir.chmod(0)
        try:
            with pytest.raises(ProvisionError,
                               match='could not be looked up') as exc:
                t.deprovision()
        finally:
            workdir.chmod(0o700)

        assert str(_saved(workdir)) in str(exc.value)
        assert cdrom.exists() and _saved(workdir).exists()

    @unless_root
    def test_destroy_keeps_a_locator_whose_inventory_cannot_be_looked_up(
            self, tmp_path):
        mgr = make_bare_manager(
            {'project': 'demo',
             'clusters': {'cluster_1': {'workdir': str(tmp_path / 'w'),
                                        'vms': {'web': {}}}}})
        hidden = tmp_path / 'hidden'
        inventory = _file(hidden / f'.boxman-teardown-{VM}.json', b'{}')
        disk_cleanup.save_teardown_locator(_locator(), VM, str(inventory))
        hidden.chmod(0)
        try:
            mgr._retire_stale_teardown_locators()
        finally:
            hidden.chmod(0o700)

        assert os.path.lexists(_locator()) and inventory.exists()
        warned = ' '.join(str(c.args[0])
                          for c in mgr.logger.warning.call_args_list)
        assert _locator() in warned and str(inventory) in warned

    @unless_root
    def test_destroy_carries_on_past_a_locator_it_cannot_read(self, tmp_path):
        mgr = make_bare_manager(
            {'project': 'demo',
             'clusters': {'cluster_1': {'workdir': str(tmp_path / 'w'),
                                        'vms': {'web': {}, 'db': {}}}}})
        disk_cleanup.save_teardown_locator(
            _locator(), VM, str(tmp_path / 'gone' / f'.boxman-teardown-{VM}.json'))
        locators = os.path.dirname(_locator())
        os.chmod(locators, 0)
        try:
            mgr._retire_stale_teardown_locators()
        finally:
            os.chmod(locators, 0o700)

        assert os.path.lexists(_locator())
        warned = ' '.join(str(c.args[0])
                          for c in mgr.logger.warning.call_args_list)
        assert _locator() in warned

    @unless_root
    def test_destroy_carries_on_past_a_locator_it_cannot_remove(
            self, tmp_path):
        mgr = make_bare_manager(
            {'project': 'demo',
             'clusters': {'cluster_1': {'workdir': str(tmp_path / 'w'),
                                        'vms': {'web': {}}}}})
        disk_cleanup.save_teardown_locator(
            _locator(), VM, str(tmp_path / 'gone' / f'.boxman-teardown-{VM}.json'))
        locators = os.path.dirname(_locator())
        os.chmod(locators, 0o500)
        try:
            mgr._retire_stale_teardown_locators()
        finally:
            os.chmod(locators, 0o700)

        assert os.path.lexists(_locator())
        warned = ' '.join(str(c.args[0])
                          for c in mgr.logger.warning.call_args_list)
        assert _locator() in warned

    def test_one_that_cannot_be_written_leaves_the_domain_defined(
            self, tmp_path, monkeypatch):
        def refuse(*_args, **_kwargs):
            raise PermissionError(13, 'Permission denied')

        monkeypatch.setattr(
            'boxman.providers.libvirt.vm_teardown.save_teardown_locator', refuse)
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])

        with pytest.raises(ProvisionError, match='could not save') as exc:
            t.deprovision()

        assert _locator() in str(exc.value)
        t.session.destroy_vm.assert_not_called()
        assert boot.exists()

    def test_an_inventory_of_an_earlier_definition_is_retired(
            self, tmp_path):
        """A locator left by an earlier definition of the vm names an
        inventory elsewhere; a capture of the domain as it is now replaces
        both, and the superseded inventory goes."""
        earlier = tmp_path / 'earlier'
        earlier.mkdir()
        stale = _saved(earlier)
        stale.write_text('{}')
        disk_cleanup.save_teardown_locator(_locator(), VM, str(stale))
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        iso = _file(workdir / f'{VM}.install.iso', b'iso')
        t = _Teardown(workdir, disks=[boot], media=[iso], records=[])

        t.deprovision()

        assert not stale.exists()
        assert json.loads(open(_locator()).read())['inventory'] == str(
            _saved(workdir))


def _inventory(**fields):
    """A StorageInventory for VM, empty but for *fields*."""
    base = dict(vm_name=VM, disk_sources=[], media_sources=[], records=None,
                records_state=disk_cleanup.RECORDS_NONE, chains={},
                boot_family=[], legacy_disks=None)
    base.update(fields)
    return disk_cleanup.StorageInventory(**base)


class TestUnsearchableDirectories:
    """A file whose directory cannot be searched is not known to be gone,
    so it is kept -- and so are the saved inventory and the locator that
    protect it, which a teardown removes once nothing is kept (#208 review
    round 4, 1)."""

    @unless_root
    @pytest.mark.parametrize("site", [
        "recorded, moved by a snapshot", "recorded and attached",
        "declared by a legacy domain", "attached to a legacy domain",
        "attached, records unknown", "attached, records unreadable",
    ])
    def test_a_file_that_cannot_be_looked_up_is_kept(self, tmp_path, site):
        other = tmp_path / 'other'
        path = _qcow2(other / f'{VM}_disk01.qcow2')
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        sources = [str(boot)]
        chains = {str(boot): [str(boot)]}
        fields = {}
        if site == "recorded, moved by a snapshot":
            fields = dict(records=[_record('disk01', path)],
                          records_state=disk_cleanup.RECORDS_PRESENT)
        elif site == "declared by a legacy domain":
            fields = dict(legacy_disks=[str(path)])
        else:
            sources.append(str(path))
            chains[str(path)] = [str(path)]
            fields = {
                "recorded and attached": dict(
                    records=[_record('disk01', path, role=ROLE_ADOPTED)],
                    records_state=disk_cleanup.RECORDS_PRESENT),
                "attached to a legacy domain": dict(legacy_disks=[]),
                "attached, records unknown": dict(
                    records_state=disk_cleanup.RECORDS_UNKNOWN),
                "attached, records unreadable": dict(
                    records_state=disk_cleanup.RECORDS_UNREADABLE),
            }[site]
        inventory = _inventory(
            disk_sources=sources, chains=chains, boot_family=[str(boot)],
            identities=fs_safety.file_identities([str(boot), str(path)]),
            **fields)
        other.chmod(0)
        try:
            outcome = disk_cleanup.remove_vm_storage(
                inventory, [str(tmp_path), str(other)], lambda: {})
        finally:
            other.chmod(0o700)

        assert str(path) in [kept for kept, _ in outcome.kept]
        assert path.exists()

    @unless_root
    def test_a_kept_file_that_turns_unsearchable_keeps_the_inventory(
            self, tmp_path):
        """The kept list decides whether the inventory and its locator go:
        a kept file that cannot be looked up by then is still kept."""
        other = tmp_path / 'other'
        adopted = _qcow2(other / 'adopted.qcow2')
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])

        def scan():
            # after every decision, before the kept list is drawn up
            other.chmod(0)
            return {}

        t.session.disk_paths_in_use.side_effect = scan
        try:
            t.deprovision()
        finally:
            other.chmod(0o700)

        assert adopted.exists() and not boot.exists()
        assert _saved(tmp_path).exists() and os.path.lexists(_locator())
        assert str(adopted) in t.warnings


class TestUnlistableDirectories:
    """The files under the VM's own names are listed from its directories,
    and a teardown decides with that listing -- at capture, and in the
    fallback for a VM undefined with nothing saved. A directory counts as
    holding none only when it does not exist; one that cannot be listed
    stops the teardown, and an entry that cannot be looked up is still a
    candidate, kept by the refusals (#208 review round 4, residual)."""

    @unless_root
    def test_an_unlistable_workdir_at_capture_leaves_the_domain_defined(
            self, tmp_path):
        """(a) Nothing undefined, nothing removed, nothing saved."""
        workdir, elsewhere = tmp_path / 'work', tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        workdir.chmod(0)
        try:
            with pytest.raises(ProvisionError, match='could not list') as exc:
                t.deprovision()
        finally:
            workdir.chmod(0o700)

        assert f'could not list {workdir} (' in str(exc.value)
        assert 'leaving it defined' in str(exc.value)
        assert 'make that directory readable' in str(exc.value)
        t.session.destroy_vm.assert_not_called()
        assert boot.exists() and cdrom.exists()
        assert not _saved(elsewhere).exists()
        assert not os.path.lexists(_locator())

    @unless_root
    def test_a_listable_unsearchable_workdir_keeps_what_is_under_the_names(
            self, tmp_path):
        """(b) Every entry there fails to be looked up; the VM-named qcow2
        CD-ROM is still a candidate, so it is kept, and so are the saved
        inventory and the locator."""
        workdir, elsewhere = tmp_path / 'work', tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        cdrom = _qcow2(workdir / f'{VM}.cd.qcow2')
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        workdir.chmod(0o400)
        try:
            t.deprovision()
        finally:
            workdir.chmod(0o700)

        assert cdrom.exists()
        assert f'left {cdrom} in place' in t.warnings
        assert _saved(elsewhere).exists() and os.path.lexists(_locator())

    @unless_root
    def test_the_fallback_with_an_unlistable_workdir_removes_nothing(
            self, tmp_path):
        """(c) Undefined, nothing saved: a workdir that can be searched but
        not listed stops the name-based fallback."""
        workdir = tmp_path / 'w'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, records=[])
        t.session.vm_storage_devices.return_value = None
        workdir.chmod(0o100)
        try:
            with pytest.raises(ProvisionError, match='could not list') as exc:
                t.deprovision()
        finally:
            workdir.chmod(0o700)

        assert f'could not list {workdir} (' in str(exc.value)
        assert boot.exists()

    # -- only the cluster workdirs are listed strictly -----------------------

    @unless_root
    def test_update_removes_a_vm_whose_adopted_disk_sits_unlistable(
            self, tmp_path):
        """An adopted disk in a directory the user cannot list -- Ubuntu's
        /var/lib/libvirt/images is root's, 0711, so searchable but not
        listable to a user, as 0111 is to its owner -- is outside every
        cluster workdir, where nothing is removed: listing it strictly only
        made update unable to remove the VM."""
        workdir, outside = tmp_path / 'work', tmp_path / 'outside'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        adopted = _qcow2(outside / 'adopted.qcow2')
        t = _Teardown(workdir, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])
        outside.chmod(0o111)
        try:
            t.update_remove()
        finally:
            outside.chmod(0o700)

        t.session.destroy_vm.assert_called()
        assert not boot.exists()
        assert adopted.exists()
        assert (f"left {adopted} in place because boxman attached it but did "
                f"not create it (role 'adopted')") in t.warnings

    @unless_root
    def test_an_adopted_disk_that_cannot_be_looked_up_keeps_everything(
            self, tmp_path):
        """Its directory cannot even be searched (000): whether the adopted
        disk is another name of a file under the VM's names cannot be told,
        so nothing is removed -- the VM is undefined, and the warning says
        what to make accessible."""
        workdir, outside = tmp_path / 'work', tmp_path / 'outside'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        adopted = _qcow2(outside / 'adopted.qcow2')
        t = _Teardown(workdir, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])
        outside.chmod(0)
        try:
            t.update_remove()
        finally:
            outside.chmod(0o700)

        t.session.destroy_vm.assert_called()
        assert boot.exists() and adopted.exists()
        assert (f'the identity of {adopted} could not be read'
                in t.warnings)
        assert 'make it accessible' in t.warnings
        assert _saved(workdir).exists() and os.path.lexists(_locator())

    @unless_root
    def test_update_with_an_unlistable_workdir_leaves_the_domain_defined(
            self, tmp_path):
        """The update path lists the directories of the attached disks; the
        cluster workdir among them is still listed strictly."""
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[])
        workdir.chmod(0)
        try:
            with pytest.raises(ProvisionError, match='could not list') as exc:
                t.update_remove()
        finally:
            workdir.chmod(0o700)

        assert f'could not list {workdir} (' in str(exc.value)
        t.session.destroy_vm.assert_not_called()
        assert boot.exists()

    @unless_root
    def test_a_workdir_reached_through_a_symlink_is_listed_strictly(
            self, tmp_path):
        """A cluster workdir is recognised by its resolved path, whichever
        way the config or libvirt spells it."""
        real = tmp_path / 'real'
        boot = _qcow2(real / f'{VM}.qcow2')
        link = tmp_path / 'link'
        link.symlink_to(real)
        t = _Teardown(link, disks=[boot], records=[])
        real.chmod(0)
        try:
            with pytest.raises(ProvisionError, match='could not list'):
                t.update_remove()
        finally:
            real.chmod(0o700)

        t.session.destroy_vm.assert_not_called()
        assert boot.exists()

    # -- #208 review round 5: a directory is skipped only once it is proved
    # -- to be none of the cluster workdirs, by identity ---------------------

    @unless_root
    def test_an_unresolvable_workdir_alias_stops_the_teardown(self, tmp_path):
        """Codex's case: the workdir is configured as ``hidden/work ->
        real``, libvirt names the sources under ``real``, ``hidden`` is 000
        and ``real`` 0300 (writable and searchable, not listable). A path
        comparison could not resolve the alias, took ``real`` for an
        outside directory and skipped it: the CD-ROM was never a
        candidate, the inventory and locator were dropped, and a later
        retry deleted it."""
        hidden, real = tmp_path / 'hidden', tmp_path / 'real'
        hidden.mkdir()
        boot = _qcow2(real / f'{VM}.qcow2')
        cdrom = _qcow2(real / f'{VM}.cd.qcow2')
        (hidden / 'work').symlink_to(real)
        t = _Teardown(hidden / 'work', disks=[boot], media=[cdrom],
                      records=[])
        hidden.chmod(0)
        real.chmod(0o300)
        try:
            with pytest.raises(ProvisionError,
                               match='could not resolve') as exc:
                t.update_remove()
        finally:
            hidden.chmod(0o700)
            real.chmod(0o700)

        assert str(hidden / 'work') in str(exc.value)
        assert 'make it accessible' in str(exc.value)
        t.session.destroy_vm.assert_not_called()
        assert boot.exists() and cdrom.exists()
        assert not _saved(real).exists()
        assert not os.path.lexists(_locator())

        # the modes restored, the VM is still defined and a retry keeps it
        t.update_remove()

        assert cdrom.exists() and not boot.exists()
        assert f'left {cdrom} in place because it is a CD-ROM' in t.warnings

    @unless_root
    def test_an_outside_directory_whose_identity_cannot_be_read_stops_it(
            self, tmp_path):
        """An unlistable directory under a parent that cannot be searched
        cannot be proved to be none of the cluster workdirs."""
        workdir, parent = tmp_path / 'work', tmp_path / 'parent'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        adopted = _qcow2(parent / 'outside' / 'adopted.qcow2')
        t = _Teardown(workdir, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])
        parent.chmod(0)
        try:
            with pytest.raises(ProvisionError,
                               match='could not resolve') as exc:
                t.update_remove()
        finally:
            parent.chmod(0o700)

        assert str(parent / 'outside') in str(exc.value)
        t.session.destroy_vm.assert_not_called()
        assert boot.exists() and adopted.exists()

    @unless_root
    def test_a_configured_workdir_that_does_not_exist_is_ignored(
            self, tmp_path):
        """A workdir that is not there cannot be the unlistable directory."""
        workdir, outside = tmp_path / 'work', tmp_path / 'outside'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        adopted = _qcow2(outside / 'adopted.qcow2')
        t = _Teardown(workdir, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])
        t.mgr.config['clusters']['cluster_2'] = {
            'workdir': str(tmp_path / 'never-created')}
        outside.chmod(0o111)
        try:
            t.update_remove()
        finally:
            outside.chmod(0o700)

        t.session.destroy_vm.assert_called()
        assert not boot.exists() and adopted.exists()

    def test_a_directory_gone_since_it_failed_to_list_holds_nothing(
            self, tmp_path, monkeypatch):
        """Listing failed, then the directory vanished: nothing is in it."""
        workdir, gone = tmp_path / 'work', tmp_path / 'gone'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        adopted = gone / 'adopted.qcow2'
        t = _Teardown(workdir, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])
        real_listing = disk_cleanup.boot_family_candidates

        def listing(directory, vm_name):
            if directory == str(gone):
                raise PermissionError(13, 'Permission denied', directory)
            return real_listing(directory, vm_name)

        monkeypatch.setattr('boxman.providers.libvirt.vm_teardown.boot_family_candidates',
                            listing)

        t.update_remove()

        t.session.destroy_vm.assert_called()
        assert not boot.exists()

    def test_a_directory_that_lists_fine_gives_what_it_always_did(
            self, tmp_path):
        for name in (f'{VM}.qcow2', f'{VM}.s1', f'{VM}.', f'{VM}.iso',
                     f'{VM}_snapshot_s1.raw', f'{VM}_disk01.qcow2',
                     f'{VM}2.qcow2', 'other.qcow2'):
            _file(tmp_path / name)
        (tmp_path / f'{VM}.d').mkdir()
        (tmp_path / f'{VM}_snapshot_d').mkdir()
        (tmp_path / f'{VM}.link').symlink_to(tmp_path / f'{VM}.qcow2')
        (tmp_path / f'{VM}.dir-link').symlink_to(tmp_path / f'{VM}.d')
        (tmp_path / f'{VM}.dangling').symlink_to(tmp_path / 'nowhere')

        listed = disk_cleanup.boot_family_candidates(str(tmp_path), VM)

        assert listed == sorted(str(tmp_path / name) for name in (
            f'{VM}.qcow2', f'{VM}.s1', f'{VM}.', f'{VM}.iso',
            f'{VM}_snapshot_s1.raw', f'{VM}.link', f'{VM}.dir-link',
            f'{VM}.dangling'))
        assert disk_cleanup.boot_family_candidates(
            str(tmp_path / 'missing'), VM) == []

    @unless_root
    @pytest.mark.parametrize("mode, listed", [(0o000, None), (0o100, None),
                                              (0o400, 2)])
    def test_what_a_directory_that_cannot_be_read_gives(self, tmp_path,
                                                        mode, listed):
        workdir = tmp_path / 'w'
        _qcow2(workdir / f'{VM}.qcow2')
        _file(workdir / f'{VM}_snapshot_s1.raw')
        _file(workdir / 'other.qcow2')
        workdir.chmod(mode)
        try:
            if listed is None:
                with pytest.raises(PermissionError):
                    disk_cleanup.boot_family_candidates(str(workdir), VM)
            else:
                assert disk_cleanup.boot_family_candidates(
                    str(workdir), VM) == [str(workdir / f'{VM}.qcow2'),
                                          str(workdir / f'{VM}_snapshot_s1.raw')]
        finally:
            workdir.chmod(0o700)


class TestLiteralVmNames:
    """The VM's names are matched literally, as every other name rule of
    the teardown is: a VM whose name holds a glob metacharacter lists only
    the files under its own names, never another VM's (#208 review round
    4, residual)."""

    @pytest.mark.parametrize("vm", ["node[1]", "node*", "node?"])
    def test_only_files_under_its_literal_names_are_listed(self, tmp_path,
                                                            vm):
        own = [_file(tmp_path / f'{vm}.qcow2'),
               _file(tmp_path / f'{vm}_snapshot_s1.raw')]
        for name in ('node1.qcow2', 'nodeX.qcow2', 'node1_snapshot_x'):
            _file(tmp_path / name)

        assert disk_cleanup.boot_family_candidates(str(tmp_path), vm) == (
            sorted(str(path) for path in own))

    def test_removing_node_1_leaves_an_undefined_node1_alone(self, tmp_path):
        prefix = 'bprj__demo__bprj_cluster_1_'
        mine = _qcow2(tmp_path / f'{prefix}node[1].qcow2')
        # the boot disk of a VM node1 that is not defined any more, so no
        # in-use scan can speak for it
        other = _qcow2(tmp_path / f'{prefix}node1.qcow2')
        t = _Teardown(tmp_path, disks=[mine], records=[])

        t.mgr._destroy_vm_and_disks('cluster_1', {'workdir': str(tmp_path)},
                                    'node[1]', {'disks': []})

        assert not mine.exists()
        assert other.exists()


class TestTheSameFileUnderAnotherName:
    """A protected file is recognised by its identity too, not only by its
    resolved path: under a bind mount, a hard link or a path boxman cannot
    resolve, the same file has another name that no resolved path
    unifies. A hard link models that here (#208, the alias review)."""

    def test_a_cdrom_also_named_for_the_vm_is_kept(self, tmp_path):
        """Scenario 1: the CD-ROM is attached by one name, and the same file
        sits under the VM's names in its workdir."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        iso = _file(tmp_path / 'isos' / 'install.iso', b'iso')
        named = _link(iso, tmp_path / f'{VM}.install.iso')
        t = _Teardown(tmp_path, disks=[boot], media=[iso], records=[])

        t.deprovision()

        assert named.exists() and not boot.exists()
        assert f'left {named} in place because it is a CD-ROM' in t.warnings

    def test_a_cdrom_given_through_a_symlink_to_another_name_is_kept(
            self, tmp_path):
        """The CD-ROM's path is a symlink to another name of the file: only
        its identity read now, links followed, is the file's."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        named = _file(tmp_path / f'{VM}.install.iso', b'iso')
        other = _link(named, tmp_path / 'isos' / 'install.iso')
        cdrom = tmp_path / 'isos' / 'current.iso'
        cdrom.symlink_to(other)
        t = _Teardown(tmp_path, disks=[boot], media=[cdrom], records=[])

        t.deprovision()

        assert named.exists() and not boot.exists()
        assert f'left {named} in place because it is a CD-ROM' in t.warnings

    def test_an_image_under_a_qcow2_cdrom_by_another_name_is_kept(
            self, tmp_path):
        """Scenario 2: a qcow2 CD-ROM is built on the boot disk, named by
        another path."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        base = _link(boot, tmp_path / 'isos' / 'base.qcow2')
        cdrom = _qcow2(tmp_path / 'isos' / 'cd.qcow2')
        t = _Teardown(tmp_path, disks=[boot], media=[cdrom], records=[])
        t.session.backing_chains.side_effect = _live({cdrom: [cdrom, base]})

        t.deprovision()

        assert boot.exists()
        assert f'left {boot} in place because it backs a CD-ROM' in t.warnings

    @needs_qemu_img
    def test_a_file_another_domain_uses_by_another_name_is_kept(
            self, tmp_path):
        """Scenario 3, through the real in-use scan (real qemu-img, a
        mocked virsh that knows one other domain)."""
        boot = _image(tmp_path / f'{VM}.qcow2')
        alias = _link(boot, tmp_path / 'other' / 'disk.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {alias}\n")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                # defined, not running
                return _virsh_result(domain_listing(args, 'vm-other')
                                     if '--all' in args else '')
            return _virsh_result(blk)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert boot.exists()
        assert f'left {boot} in place because domain vm-other uses it' in (
            t.warnings)

    def test_an_adopted_disk_also_named_for_the_vm_is_kept(self, tmp_path):
        """Scenario 4: an adopted disk is attached by one name, and the same
        file sits under the VM's names in its workdir."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        adopted = _qcow2(tmp_path / 'shared' / 'data.qcow2')
        named = _link(adopted, tmp_path / f'{VM}.data.qcow2')
        t = _Teardown(tmp_path, disks=[boot, adopted],
                      records=[_record('shared', adopted, role=ROLE_ADOPTED,
                                       target='vdb')])

        t.deprovision()

        assert named.exists() and adopted.exists()
        assert not boot.exists()

    def test_a_chain_kept_by_another_name_keeps_its_layer(self, tmp_path):
        """The chain-whole rule: a boot overlay is kept because its base,
        named by another path, is not the VM's -- the same file under the
        VM's names is kept too."""
        base = _qcow2(tmp_path / f'{VM}.qcow2')
        alias = _link(base, tmp_path / 'shared' / 'base.qcow2')
        head = _qcow2(tmp_path / f'{VM}.s1')
        t = _Teardown(tmp_path, disks=[head], records=[])
        t.session.backing_chains.side_effect = _live({head: [head, alias]})

        t.deprovision()

        assert base.exists() and head.exists()

    @needs_qemu_img
    def test_a_head_kept_by_another_names_refusal_keeps_its_own_base(
            self, tmp_path):
        """Codex's case (#208 review round 6, 1): one head, hard-linked
        into two workdirs, whose relative backing name resolves to a
        different base in each. Replacing it under one name keeps it under
        both -- and each name's own base with it."""
        a, b = tmp_path / 'a', tmp_path / 'b'
        base_a = _image(a / f'{VM}.qcow2')
        base_b = _image(b / f'{VM}.qcow2')
        head_a = a / f'{VM}.s1'
        subprocess.run(['qemu-img', 'create', '-q', '-f', 'qcow2', '-b',
                        f'{VM}.qcow2', '-F', 'qcow2', str(head_a)],
                       check=True)
        head_b = _link(head_a, b / f'{VM}.s1')
        t = _Teardown(a, disks=[head_a, head_b], records=[])
        t.mgr.config['clusters']['cluster_2'] = {'workdir': str(b)}
        _production_chains(t)

        def replace(*_args, **_kwargs):
            fresh = a / 'fresh'
            fresh.write_bytes(b'someone else')
            fresh.replace(head_a)

        t.session.destroy_vm.side_effect = replace

        t.update_remove()

        assert head_a.read_bytes() == b'someone else'
        assert base_a.exists() and head_b.exists() and base_b.exists()
        chain = subprocess.run(['qemu-img', 'info', '--backing-chain', '-U',
                                str(head_b)], capture_output=True)
        assert chain.returncode == 0, chain.stderr

    def test_a_name_already_unlinked_holds_nothing_up(self, tmp_path):
        """The head's first name is unlinked before its second is found
        replaced: the first name's base no longer holds anything up, and
        goes; the second keeps its own."""
        a, b = tmp_path / 'a', tmp_path / 'b'
        base_a, base_b = _qcow2(a / f'{VM}.qcow2'), _qcow2(b / f'{VM}.qcow2')
        head_a = _qcow2(a / f'{VM}.s1')
        head_b = _link(head_a, b / f'{VM}.s1')
        t = _Teardown(a, disks=[head_a, head_b], records=[])
        t.mgr.config['clusters']['cluster_2'] = {'workdir': str(b)}
        t.session.backing_chains.side_effect = _live(
            {head_a: [head_a, base_a], head_b: [head_b, base_b]})

        def replace(*_args, **_kwargs):
            fresh = b / 'fresh'
            fresh.write_bytes(b'QFI\xfb someone else')
            fresh.replace(head_b)

        t.session.destroy_vm.side_effect = replace

        t.update_remove()

        assert not head_a.exists() and not base_a.exists()
        assert head_b.read_bytes() == b'QFI\xfb someone else'
        assert base_b.exists()

    def test_a_layer_kept_by_withdrawal_keeps_what_is_below_it_too(
            self, tmp_path):
        """Transitively: a kept head keeps its middle layer, whose other
        name heads another chain -- which keeps its own base."""
        a1, a2 = _qcow2(tmp_path / f'{VM}.a1'), _qcow2(tmp_path / f'{VM}.a2')
        b1 = _link(a2, tmp_path / f'{VM}.b1')
        b2 = _qcow2(tmp_path / f'{VM}.b2')
        t = _Teardown(tmp_path, disks=[a1, b1], records=[])
        t.session.backing_chains.side_effect = _live({a1: [a1, a2],
                                                      b1: [b1, b2]})

        def replace(*_args, **_kwargs):
            fresh = tmp_path / 'fresh'
            fresh.write_bytes(b'QFI\xfb someone else')
            fresh.replace(a1)

        t.session.destroy_vm.side_effect = replace

        t.deprovision()

        assert a1.read_bytes() == b'QFI\xfb someone else'
        assert a2.exists() and b1.exists() and b2.exists()

    def test_a_data_disks_file_is_never_decided_by_another_name(
            self, tmp_path):
        """Extra-disk files are never decided by name -- nor under another
        name of the same file among the VM's names."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        data = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        other = _link(data, tmp_path / f'{VM}.disk01-copy')
        t = _Teardown(tmp_path, disks=[boot, data],
                      records=[_record('disk01', data)])

        t.deprovision([{'name': 'disk01'}])

        assert not boot.exists() and not data.exists()
        assert other.exists()

    def test_a_snapshot_chain_holding_a_cdrom_by_another_name_is_kept(
            self, tmp_path):
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        base = _qcow2(tmp_path / f'{VM}_disk01.qcow2')
        head = _qcow2(tmp_path / f'{VM}_disk01.s1')
        cdrom = _link(head, tmp_path / 'isos' / 'cd.iso')
        t = _Teardown(tmp_path, disks=[boot, head], media=[cdrom],
                      records=[_record('disk01', base)])
        t.session.backing_chains.side_effect = _live({head: [head, base]})

        t.deprovision([{'name': 'disk01'}])

        assert head.exists() and base.exists()
        assert f'{head} in its chain is a media source of the vm' in (
            t.warnings)

    def test_a_refusal_under_one_name_blocks_admitting_the_other(
            self, tmp_path):
        one = _file(tmp_path / 'one')
        other = _link(one, tmp_path / 'other')
        admission = disk_cleanup._Admission(disk_cleanup._Identities(
            fs_safety.file_identities([str(one), str(other)]), ()))

        admission.refuse(str(one), 'kept')
        admission.admit(str(other))

        assert admission.admitted == {}

    def test_a_refusal_under_one_name_withdraws_the_others_admission(
            self, tmp_path):
        one = _file(tmp_path / 'one')
        other = _link(one, tmp_path / 'other')
        admission = disk_cleanup._Admission(disk_cleanup._Identities(
            fs_safety.file_identities([str(one), str(other)]), ()))

        admission.admit(str(other))
        admission.refuse(str(one), 'kept')

        assert admission.admitted == {}
        assert not admission.is_admitted_as(str(other))

    @unless_root
    def test_a_protected_path_that_cannot_be_resolved_keeps_everything(
            self, tmp_path):
        """The CD-ROM is named through a directory boxman cannot search, so
        whether it is one of the files under the VM's names cannot be told:
        everything is kept, and the warning names it."""
        workdir, hidden = tmp_path / 'w', tmp_path / 'hidden'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        named = _file(workdir / f'{VM}.install.iso', b'iso')
        hidden.mkdir()
        (hidden / 'link').symlink_to(workdir)
        cdrom = hidden / 'link' / f'{VM}.install.iso'
        t = _Teardown(workdir, disks=[boot], media=[cdrom], records=[])
        hidden.chmod(0)
        try:
            t.deprovision()
        finally:
            hidden.chmod(0o700)

        assert boot.exists() and named.exists()
        assert str(cdrom) in t.warnings
        assert 'make it accessible' in t.warnings
        assert _saved(workdir).exists()


class TestRunningDomainWithABlockJob:
    """Another running domain's block copy writes into its destination:
    a file under this VM's names that is one is kept (#208, the mirror
    analysis)."""

    @needs_qemu_img
    def test_a_block_copy_into_a_file_under_the_vms_names_keeps_it(
            self, tmp_path):
        boot = _image(tmp_path / f'{VM}.qcow2')
        destination = _image(tmp_path / f'{VM}.copy.qcow2')
        source = _image(tmp_path / 'other' / 'disk.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {source}\n")
        live = ("<domain><devices><disk type='file' device='disk'>"
                f"<source file='{source}' index='1'/><backingStore/>"
                f"<mirror type='file' file='{destination}' format='qcow2' "
                "job='copy'><format type='qcow2'/>"
                f"<source file='{destination}' index='2'/><backingStore/>"
                "</mirror><target dev='vda'/></disk></devices></domain>")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, 'vm-other'))
            if args[0] == 'dumpxml':
                return _virsh_result(live)
            return _virsh_result(blk)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert destination.exists()
        assert (f'left {destination} in place because domain vm-other uses '
                f'it') in t.warnings
        assert not boot.exists()


class TestASiblingGoneMidScan:
    """deprovision tears VMs down in parallel: a sibling listed when this
    VM's in-use scan starts can be undefined by its own teardown before the
    scan reads it. Gone from a fresh listing, it holds nothing, and this VM
    keeps nothing because of it (#213)."""

    def test_a_sibling_undefined_mid_scan_keeps_nothing_of_ours(
            self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        listings = iter([('vm-sibling',), ()])

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, *next(listings))
                                     if '--all' in args else '')
            # undefined by its own teardown since the listing
            return _virsh_result('', ok=False)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert not boot.exists()
        assert 'another domain' not in t.warnings

    def test_one_whose_source_is_spelled_with_dotdot_keeps_nothing_either(
            self, tmp_path):
        """libvirt keeps a source's spelling -- heads/../sibling.qcow2 --
        and the absence probe reads only normalised paths: a sibling
        undefined mid-scan, whose teardown then moved that file into its
        removal directory, is gone all the same (review round 8, 2)."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        listings = iter([('vm-sibling',), ()])
        (tmp_path / 'heads').mkdir()
        sibling = _file(tmp_path / 'sibling.qcow2')
        removing = tmp_path / '.boxman-removing-sibling'
        removing.mkdir()
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {tmp_path}/heads/../sibling.qcow2\n")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, *next(listings))
                                     if '--all' in args else '')
            if args[0] == 'domblklist':
                if '--inactive' in args:
                    # undefined since; its teardown moves the file away
                    sibling.rename(removing / sibling.name)
                return _virsh_result(blk)
            return _virsh_result('', ok=False)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert not boot.exists()
        assert 'another domain' not in t.warnings

    def test_a_sibling_renamed_mid_scan_keeps_what_it_uses(
            self, tmp_path, captured_logs):
        """virsh domrename between the listing and the sibling's query: the
        old name no longer answers, and a fresh listing names its UUID under
        the new one -- the same domain, with the same disks, one of them
        this VM's boot disk. The scan fails, and the disk is kept (review
        round 8, 1)."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[])
        listings = iter([('vm-sibling',),
                         ((domain_uuid('vm-sibling'), 'vm-renamed'),)])
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {boot}\n")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, *next(listings))
                                     if '--all' in args else '')
            if args[0] == 'domblklist' and args[1] == 'vm-renamed':
                return _virsh_result(blk)
            # the old name no longer answers
            return _virsh_result('', ok=False)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert boot.exists()
        # the file kept names what failed the scan (#294, finding 3)
        assert (f'left {boot} in place because could not check whether '
                f'another domain uses it: domain vm-sibling was renamed '
                f'vm-renamed while the in-use scan read it') in t.warnings
        assert 'domain vm-sibling was renamed vm-renamed' in captured_logs.text


class TestASourceSpelledThroughASymlinkAndDotdot:
    """``<dir>/link/../x`` names a file in the directory above the link's
    target, and a workdir configured that way keeps the spelling. Such a
    file is removed, or the teardown fails naming it; it is never left
    unreported (#257)."""

    @staticmethod
    def _inventory(tmp_path):
        actual = tmp_path / 'actual'
        (actual / 'deep').mkdir(parents=True)
        (tmp_path / 'link').symlink_to(actual / 'deep',
                                       target_is_directory=True)
        memory = _file(actual / f'{VM}_snapshot_s1.raw')
        path = str(tmp_path / 'link' / '..' / memory.name)
        inventory = _inventory(
            boot_family=[path],
            identities=fs_safety.file_identities([path]))
        return actual, memory, path, inventory

    def test_it_is_removed(self, tmp_path):
        actual, memory, path, inventory = self._inventory(tmp_path)

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(actual)], lambda: {})

        assert outcome.removed == [path] and outcome.kept == []
        assert not memory.exists()
        assert sorted(p.name for p in actual.iterdir()) == ['deep']

    def test_a_claim_that_fails_with_the_file_still_there_fails_the_teardown(
            self, tmp_path, monkeypatch):
        """Something removed the private directory before the claim: the
        file is still there, so it is not taken for gone."""
        actual, memory, path, inventory = self._inventory(tmp_path)
        rename = os.rename

        def vanished(src, dst, *args, **kwargs):
            os.rmdir(os.path.dirname(dst))
            return rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, 'rename', vanished)

        with pytest.raises(FileNotFoundError) as raised:
            disk_cleanup.remove_vm_storage(
                inventory, [str(actual)], lambda: {})

        # named in the error the teardown fails with
        assert raised.value.filename == path
        assert memory.read_bytes() == b'data'
        assert sorted(p.name for p in actual.iterdir()) == sorted(
            ['deep', memory.name])


class TestRunningDomainWithAMissingSource:
    """Another domain still running with a deleted image attached can hold
    it open in QEMU together with the images below it: a base of it that
    still exists must not read as unused (#208 review round 4, 2)."""

    @needs_qemu_img
    def test_a_mirror_on_a_second_disk_with_the_same_source_keeps_all(
            self, tmp_path):
        """#208 review round 6, 2: the same deleted head on two live disks,
        a block copy running on the second into a file under this VM's
        names. The scan cannot tell what that domain holds, so it fails,
        and the copy's destination is kept."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        destination = _qcow2(tmp_path / f'{VM}.copy.qcow2')
        base = _image(tmp_path / 'other' / 'base.qcow2')
        head = _image(tmp_path / 'other' / 'head.qcow2', backing=base)
        head.unlink()
        t = _Teardown(tmp_path, disks=[boot], records=[])
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {head}\n"
               f" file   disk     vdb      {head}\n")
        chain = ("<backingStore type='file' index='2'><format type='qcow2'/>"
                 f"<source file='{base}'/><backingStore/></backingStore>")
        live = ("<domain><devices>"
                "<disk type='file' device='disk'>"
                f"<source file='{head}' index='1'/>{chain}"
                "<target dev='vda'/><readonly/></disk>"
                "<disk type='file' device='disk'>"
                f"<source file='{head}' index='3'/>{chain}"
                "<mirror type='file' job='copy' ready='yes'>"
                f"<format type='qcow2'/><source file='{destination}'/>"
                "</mirror><target dev='vdb'/><readonly/></disk>"
                "</devices></domain>")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, 'vm-other'))
            if args[0] == 'domstate':
                return _virsh_result('running\n')
            if args[0] == 'dumpxml':
                return _virsh_result(live)
            return _virsh_result(blk)

        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert destination.exists() and boot.exists()
        assert (f'left {destination} in place because could not check '
                f'whether another domain uses it') in t.warnings

    @needs_qemu_img
    def test_the_base_of_an_unlinked_head_it_holds_is_kept(self, tmp_path):
        """The running domain holds exactly the chain libvirt records in
        its live definition: the base is kept as used by it, and an
        unrelated file of the VM is removed as usual."""
        boot = _image(tmp_path / f'{VM}.qcow2')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        head = _image(tmp_path / 'other' / 'head.qcow2', backing=boot)
        head.unlink()
        t = _Teardown(tmp_path, disks=[boot], records=[])
        blk = (" Type   Device   Target   Source\n"
               "------------------------------------\n"
               f" file   disk     vda      {head}\n")
        live = ("<domain><devices><disk type='file' device='disk'>"
                f"<source file='{head}' index='1'/>"
                "<backingStore type='file' index='2'><format type='qcow2'/>"
                f"<source file='{boot}'/><backingStore/></backingStore>"
                "<target dev='vda'/></disk></devices></domain>")

        def virsh_execute(*args, **kwargs):
            if args[0] == 'list':
                return _virsh_result(domain_listing(args, 'vm-other'))
            if args[0] == 'domstate':
                return _virsh_result('running\n')
            if args[0] == 'dumpxml':
                return _virsh_result(live)
            return _virsh_result(blk)

        # the real in-use scan: real qemu-img and absence probe, a mocked
        # virsh that knows one other, running, domain
        real = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.disk_paths_in_use.side_effect = real.disk_paths_in_use
        with patch('boxman.providers.libvirt.session.VirshCommand') as virsh:
            virsh.return_value.execute.side_effect = virsh_execute
            t.deprovision()

        assert boot.exists()
        assert (f'left {boot} in place because domain vm-other uses it'
                in t.warnings)
        assert not memory.exists()


def _malformed(tmp_path, layout):
    """A saved inventory for VM, well-formed JSON, bent into *layout*."""
    base = disk_cleanup.StorageInventory(
        vm_name=VM, disk_sources=['/w/a'], media_sources=[],
        records=[_record('disk01', '/w/a')], records_state='present',
        chains={'/w/a': ['/w/a']}, boot_family=['/w/a'], legacy_disks=None,
        identities={'/w/a': (1, 2)}, targets={'/w/a': 'vdb'})
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    data = json.loads(open(disk_cleanup.save_teardown_inventory(
        base, str(scratch))).read())
    record = data['records'][0]
    return {
        "a list": [],
        "a string": "inventory",
        "version true": {**data, "version": True},
        "present records missing": {**data, "records": None},
        "a record of numbers": {**data, "records": [{**record, "name": 1}]},
        "a record short of a field": {
            **data, "records": [{k: v for k, v in record.items()
                                 if k != "role"}]},
        "disk sources a string": {**data, "disk_sources": "/w/a"},
        "a chain a string": {**data, "chains": {"/w/a": "/w/a"}},
        "identities of booleans": {**data,
                                   "identities": {"/w/a": [True, False]}},
        "an identity of three": {**data, "identities": {"/w/a": [1, 2, 3]}},
        "targets of lists": {**data, "targets": {"/w/a": ["vdb"]}},
        "boot family of numbers": {**data, "boot_family": [1]},
        "memory images a list": {**data, "memory_images": ["/s/a.raw"]},
        "memory images of numbers": {**data, "memory_images": {"s1": 1}},
        "overlays a list": {**data, "overlays": ["/ov/a.s1"]},
        "overlays of strings": {**data, "overlays": {"s1": "/ov/a.s1"}},
        "overlay chains a list": {**data, "overlay_chains": ["/ov/a.s1"]},
        "overlay chains changed a list": {**data,
                                          "overlay_chains_changed": ["a"]},
    }[layout]


class TestTeardownWithoutSudo:
    """Under ``use_sudo: false`` -- the default -- qemu-img runs as the
    user, and libvirt makes every clone disk a 0600 pool volume the user
    cannot read: every teardown kept every boot disk, and the next
    ``provision`` failed on them. The chains are read through libvirt now,
    the teardown's and the in-use scan's alike (#221)."""

    @staticmethod
    def _pool(tmp_path, *disks):
        """*disks* -- ``(path, backing)`` -- as virt-clone leaves them:
        0600 volumes of the pool on their workdir."""
        host = FakeHost()
        for disk, backing in disks:
            host.add(str(disk),
                     backing=None if backing is None else str(backing))
        host.define_pool('cluster_1', str(tmp_path))
        return host

    @staticmethod
    @contextlib.contextmanager
    def _production(t, host, scan=False):
        """*t*'s session reading chains -- and scanning, when *scan* -- the
        way production does, every command answered by *host*."""
        session = LibVirtSession(config={'provider': {'libvirt': {}}})
        t.session.backing_chains.side_effect = session.backing_chains
        if scan:
            t.session.disk_paths_in_use.side_effect = (
                session.disk_paths_in_use)
        with shell_answered_by(host.run):
            yield

    def _deprovision(self, t, host, scan=False):
        with self._production(t, host, scan):
            t.deprovision()

    def test_the_boot_disk_goes(self, tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        host = self._pool(tmp_path, (boot, None))
        t = _Teardown(tmp_path, disks=[boot], records=[])

        self._deprovision(t, host)

        assert list(tmp_path.iterdir()) == []
        assert t.warnings == ''
        assert host.asked('vol-dumpxml') == [(str(boot),)]

    def test_a_boot_disk_under_a_snapshot_overlay_goes_with_it(self,
                                                               tmp_path):
        boot = _file(tmp_path / f'{VM}.qcow2')
        overlay = _file(tmp_path / f'{VM}.s1')
        host = self._pool(tmp_path, (overlay, boot), (boot, None))
        t = _Teardown(tmp_path, disks=[overlay], records=[])

        self._deprovision(t, host)

        assert list(tmp_path.iterdir()) == []
        assert t.warnings == ''
        assert host.asked('pool-refresh') == [('cluster_1',)]

    def test_a_snapshot_overlay_its_pool_has_not_listed_goes_too(
            self, tmp_path):
        """``snapshot take`` adds ``<vm>.<snapshot>`` over the boot disk and
        refreshes no pool, so libvirt knows no volume there until the pool
        on its directory is refreshed (as on the test runner)."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        overlay = _file(tmp_path / f'{VM}.s1')
        memory = _file(tmp_path / f'{VM}_snapshot_s1.raw')
        host = self._pool(tmp_path, (boot, None))
        host.add(str(overlay), backing=str(boot))
        t = _Teardown(tmp_path, disks=[overlay], records=[])

        self._deprovision(t, host)

        assert list(tmp_path.iterdir()) == []
        assert not memory.exists()
        assert t.warnings == ''

    def test_a_disk_libvirt_cannot_describe_is_still_kept(self, tmp_path):
        """No pool lists it: fail closed, and say so, as before."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        host = FakeHost()
        host.add(str(boot))
        t = _Teardown(tmp_path, disks=[boot], records=[])

        self._deprovision(t, host)

        assert boot.exists()
        assert 'backing chains of the vm' in t.warnings
        assert host.asked('vol-pool') == [(str(boot),)]

    def test_the_in_use_scan_reads_a_siblings_disk_through_libvirt(
            self, tmp_path):
        """A parallel deprovision: the sibling's disk is a 0600 volume too,
        and a scan that cannot read it keeps everything of every VM."""
        boot = _file(tmp_path / f'{VM}.qcow2')
        sibling = _file(tmp_path / f'{OTHER}.qcow2')
        host = self._pool(tmp_path, (boot, None), (sibling, None))
        host.define_domain(OTHER, ('file', 'disk', 'vda', str(sibling)),
                           running=True)
        t = _Teardown(tmp_path, disks=[boot], records=[])

        self._deprovision(t, host, scan=True)

        assert not boot.exists() and sibling.exists()
        assert t.warnings == ''
        assert (str(sibling),) in host.asked('vol-dumpxml')

    def test_a_retried_teardown_reads_what_is_left_through_libvirt(
            self, tmp_path):
        """Interrupted after removing the head of the boot chain, a retry
        reads what is left of the chain through libvirt too -- each chain
        after a refresh of its own (#221 review R1)."""
        base = _qcow2(tmp_path / f'{VM}.qcow2')
        head = _qcow2(tmp_path / f'{VM}.s1')
        iso = _file(tmp_path / 'tools.iso', b'iso')
        host = self._pool(tmp_path, (head, base), (base, None), (iso, None))
        t = _Teardown(tmp_path, disks=[head], media=[iso], records=[])

        with self._production(t, host):
            TestRetriedTeardown._interrupt_at(t, base)
        assert not head.exists() and base.exists()
        del host.files[str(head)]
        # the head's chain and the CD-ROM's
        assert host.asked('pool-refresh') == [('cluster_1',)] * 2

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        self._deprovision(t, host)

        assert not base.exists() and iso.exists()
        assert t.warnings == ''
        # the CD-ROM's chain, and what is left of the head's
        assert host.asked('pool-refresh') == [('cluster_1',)] * 4


class TestMemoryImagesInASnapshotDir:
    """A cluster's ``memory_snapshot_dir`` holds its VMs' memory images,
    written there by ``snapshot take``. A teardown removes from it only the
    images the VM's own snapshots recorded, exactly as boxman names them —
    ``<vm>_snapshot_<snapshot>.raw``, or the ``.raw.zst`` compression left —
    by every rule a workdir's files go by. A name is not enough: every
    cluster's directory is looked at, and another VM's full name can begin
    with this one's."""

    @staticmethod
    def _dirs(tmp_path):
        workdir, snaps = tmp_path / 'work', tmp_path / 'snaps'
        workdir.mkdir()
        snaps.mkdir()
        return workdir, snaps

    def test_its_recorded_memory_images_go_and_the_directory_stays(
            self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        overlay = _file(workdir / f'{VM}.s1')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        zst = _file(snaps / f'{VM}_snapshot_s2.raw.zst')
        t = _Teardown(workdir, disks=[overlay], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw),
                                     's2': str(snaps / f'{VM}_snapshot_s2.raw')})

        t.deprovision()

        assert not (boot.exists() or overlay.exists() or raw.exists()
                    or zst.exists())
        assert snaps.is_dir() and list(snaps.iterdir()) == []
        assert t.warnings == ''

    def test_nothing_else_of_the_vms_there_is_a_candidate(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        _qcow2(workdir / f'{VM}.qcow2')
        kept = [_qcow2(snaps / f'{VM}.qcow2'),
                _file(snaps / f'{VM}.s1'),
                _file(snaps / f'{VM}_snapshot_s1.txt'),
                _file(snaps / f'{VM}_snapshot_s1.raw.gz'),
                _qcow2(snaps / f'{VM}_disk01.qcow2'),
                _file(snaps / f'{OTHER}_snapshot_s1.raw')]
        t = _Teardown(workdir, disks=[], records=[], memory_snapshot_dir=snaps)

        t.deprovision()

        assert all(path.exists() for path in kept)
        assert t.warnings == ''

    def test_another_vms_image_its_name_begins_with_is_kept(self, tmp_path):
        """VM ``web`` of ``cluster_1`` is ``V``, and VM ``replica`` of
        ``cluster_1_web_snapshot`` is ``V_snapshot_replica``: its memory
        image of ``s1`` is named as V's of a snapshot ``replica_snapshot_s1``
        would be. No snapshot of V recorded it, so it stays."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        own = _file(snaps / f'{VM}_snapshot_s1.raw')
        snaps2 = tmp_path / 'snaps2'
        replica = _file(snaps2 / f'{VM}_snapshot_replica_snapshot_s1.raw',
                        b'replica RAM')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(own)})
        t.mgr.config['clusters']['cluster_1_web_snapshot'] = {
            'workdir': str(tmp_path / 'work2'),
            'memory_snapshot_dir': str(snaps2), 'vms': {'replica': {}}}

        t.deprovision()

        assert not (boot.exists() or own.exists())
        assert replica.read_bytes() == b'replica RAM'
        assert f'left {replica} in place because none of its snapshots ' \
               f'recorded it' in t.warnings

    def test_one_recorded_but_not_named_as_boxman_names_it_is_kept_and_named(
            self, tmp_path):
        """A snapshot taken by hand can save the memory anywhere, under any
        name: that file is not boxman's."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        mine = _file(snaps / 'my-ram.raw', b'mine')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(mine)})

        t.deprovision()

        assert not boot.exists()
        assert mine.read_bytes() == b'mine'
        assert f'left {mine} in place because it is not named as boxman ' \
               f'names' in t.warnings
        assert "snapshot 's1'" in t.warnings

    def test_one_recorded_in_another_clusters_workdir_goes(self, tmp_path):
        """Left in another cluster's workdir by an earlier
        memory_snapshot_dir, it is still in a directory boxman manages."""
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(tmp_path / 'work2' / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(raw)})
        t.mgr.config['clusters']['cluster_2'] = {
            'workdir': str(tmp_path / 'work2'), 'vms': {}}

        t.deprovision()

        assert not (boot.exists() or raw.exists())
        assert t.warnings == ''

    def test_a_recorded_disk_named_like_a_memory_image_there_is_kept(
            self, tmp_path):
        """A raw data disk ``snapshot_x`` is ``<vm>_snapshot_x.raw``: an
        extra disk is never decided by name, and a recorded one only ever
        goes from a cluster workdir."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(snaps / f'{VM}_snapshot_x.raw', b'raw data disk')
        t = _Teardown(workdir, disks=[boot, data],
                      records=[_record('snapshot_x', data)],
                      memory_snapshot_dir=snaps)

        t.deprovision([{'name': 'snapshot_x', 'driver': {'type': 'raw'}}])

        assert not boot.exists()
        assert data.read_bytes() == b'raw data disk'
        assert f'left {data} in place' in t.warnings
        assert 'outside every cluster workdir' in t.warnings
        assert 'none of its snapshots recorded it' not in t.warnings

    def test_a_recorded_symlink_is_kept(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        _qcow2(workdir / f'{VM}.qcow2')
        target = _file(tmp_path / 'elsewhere' / 'precious.raw', b'precious')
        link = snaps / f'{VM}_snapshot_s1.raw'
        os.symlink(target, link)
        t = _Teardown(workdir, disks=[], records=[], memory_snapshot_dir=snaps,
                      memory_images={'s1': str(link)})

        t.deprovision()

        assert os.path.islink(link)
        assert target.read_bytes() == b'precious'
        assert f'left {link} in place because it is a symlink' in t.warnings

    def test_one_another_domain_uses_is_kept(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[], records=[], memory_snapshot_dir=snaps,
                      in_use={str(raw): OTHER},
                      memory_images={'s1': str(raw)})

        t.deprovision()

        assert raw.exists()
        assert t.warnings == f'{VM}: left {raw} in place because domain ' \
                             f'{OTHER} uses it'

    def test_one_recorded_through_another_name_of_the_directory_goes(
            self, tmp_path):
        """The directory is matched by what it is, not by how it is
        spelled."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        os.symlink(snaps, tmp_path / 'alias')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=tmp_path / 'alias',
                      memory_images={'s1': str(raw)})

        t.deprovision()

        assert not (boot.exists() or raw.exists())
        assert t.warnings == ''

    def test_a_missing_memory_snapshot_dir_holds_none(self, tmp_path):
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=tmp_path / 'not-made-yet')

        t.deprovision()

        assert not boot.exists()
        assert t.warnings == ''

    @unless_root
    def test_an_unlistable_memory_snapshot_dir_is_named_and_the_rest_goes(
            self, tmp_path):
        """Nothing there is removed by its name, so listing it only names
        what no snapshot recorded: the teardown goes on, and keeps what it
        cannot inspect there."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)})
        snaps.chmod(0)
        try:
            t.deprovision()
        finally:
            snaps.chmod(0o700)

        assert not boot.exists()
        assert raw.exists()
        assert f'left {raw} in place because it could not be inspected' in (
            t.warnings)
        assert f'could not list {snaps}' in t.warnings

    def test_a_vm_gone_from_the_config_loses_them_too(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)})

        t.update_remove()

        assert not (boot.exists() or raw.exists())
        assert t.warnings == ''

    def test_a_retry_removes_what_the_first_pass_kept(self, tmp_path):
        """Decided with the saved inventory, once the domain is gone."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps, in_use={str(raw): OTHER},
                      memory_images={'s1': str(raw)})
        t.deprovision()
        assert raw.exists() and _saved(workdir).exists()

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.session.snapshot_memory_images.return_value = {}
        t.mgr.logger.reset_mock()

        t.deprovision()

        assert not raw.exists()
        assert not _saved(workdir).exists()
        assert t.warnings == ''

    @unless_root
    def test_a_retry_whose_directory_cannot_be_looked_up_keeps_it(
            self, tmp_path):
        """Between the interrupted pass and the retry, memory_snapshot_dir
        became a symlink to ``locked/hop/../../memory`` with ``hop`` itself
        a symlink, under an unsearchable ``locked``: it is
        ``elsewhere/memory``, but folding ``..`` unread made it the
        directory the image is in."""
        workdir, snaps = tmp_path / 'work', tmp_path / 'memory'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      in_use={str(boot): OTHER, str(raw): OTHER},
                      memory_images={'s1': str(raw)})
        t.deprovision()
        assert raw.exists() and _saved(workdir).exists()

        (tmp_path / 'elsewhere' / 'a' / 'b').mkdir(parents=True)
        (tmp_path / 'elsewhere' / 'memory').mkdir()
        (tmp_path / 'locked').mkdir()
        os.symlink(tmp_path / 'elsewhere' / 'a' / 'b',
                   tmp_path / 'locked' / 'hop')
        moved = tmp_path / 'moved'
        os.symlink(tmp_path / 'locked' / 'hop' / '..' / '..' / 'memory', moved)
        t.mgr.config['clusters']['cluster_1']['memory_snapshot_dir'] = str(moved)
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()
        (tmp_path / 'locked').chmod(0)
        try:
            t.deprovision()
        finally:
            (tmp_path / 'locked').chmod(0o700)

        assert raw.exists()
        assert f'left {raw} in place because whether it is in a cluster ' \
               f'workdir or memory_snapshot_dir cannot be told' in t.warnings

    def test_a_vm_undefined_with_nothing_saved_keeps_them_and_names_them(
            self, tmp_path):
        """Its snapshots went with the domain, so nothing says which image
        there is its own."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw.zst')
        t = _Teardown(workdir, rows=[], records=[], memory_snapshot_dir=snaps)
        t.session.vm_storage_devices.return_value = None

        t.deprovision()

        assert not boot.exists()
        assert raw.exists()
        assert f'left {raw} in place because none of its snapshots ' \
               f'recorded it' in t.warnings


    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_its_recorded_images_beside_a_boot_disk_there_go_too(
            self, tmp_path, path):
        """A boot disk in the memory_snapshot_dir makes the images beside it
        its family too, which ``update`` lists: those its snapshots
        recorded are still decided by what they recorded, whichever
        teardown finds them, and the boot disk stays outside the workdir."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(snaps / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        zst = _file(snaps / f'{VM}_snapshot_s1.raw.zst')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)})

        getattr(t, path)()

        assert boot.exists()
        assert not (raw.exists() or zst.exists())
        if path == "update_remove":
            # listed there, the boot disk is not left to what they recorded:
            # kept, as outside the workdir, and named
            assert (f'{boot}' in t.warnings
                    and 'outside every cluster workdir' in t.warnings)


    @pytest.mark.parametrize("path", ["deprovision", "update_remove"])
    def test_one_no_snapshot_records_goes_from_a_workdir_that_is_the_dir(
            self, tmp_path, path):
        """The workdir itself the memory_snapshot_dir: a memory image of the
        vm's there is its family, as in any workdir, recorded or not."""
        workdir = tmp_path / 'work'
        workdir.mkdir()
        boot = _qcow2(workdir / f'{VM}.qcow2')
        old = _file(workdir / f'{VM}_snapshot_old.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=workdir)

        getattr(t, path)()

        assert not (boot.exists() or old.exists())

    def test_one_beside_a_boot_disk_outside_every_such_dir_is_named(
            self, tmp_path):
        """Beside a boot disk outside every workdir and memory_snapshot_dir,
        a memory image under the vm's name is its family: kept, as outside
        them, and named."""
        workdir, snaps = self._dirs(tmp_path)
        elsewhere = tmp_path / 'elsewhere'
        boot = _qcow2(elsewhere / f'{VM}.qcow2')
        raw = _file(elsewhere / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps)

        t.update_remove()

        assert boot.exists() and raw.exists()
        assert f'left {raw} in place' in t.warnings

    @pytest.mark.parametrize("how", ["media", "under media"])
    def test_one_the_vm_attaches_as_media_there_is_kept_and_named(
            self, tmp_path, how):
        """Left to what the snapshots recorded, an image no snapshot
        records but the vm attaches as a CD-ROM, or under one, was decided
        by nothing: with nothing kept, the inventory that says what it is
        went too, and a later teardown finding it in a workdir (the
        memory_snapshot_dir a bind mount of one) removed it."""
        workdir, snaps = self._dirs(tmp_path)
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        boot = snaps / f'{VM}.qcow2'          # already gone
        if how == "media":
            media, chains = [raw], {}
        else:
            seed = _qcow2(tmp_path / 'elsewhere' / 'seed.qcow2')
            media, chains = [seed], {seed: [seed, raw]}
        t = _Teardown(workdir, disks=[boot], media=media, records=[],
                      memory_snapshot_dir=snaps)
        t.session.backing_chains.side_effect = _live(chains)

        t.update_remove()

        assert raw.exists()
        assert str(raw) in t.warnings and 'CD-ROM' in t.warnings
        assert _inventories(tmp_path), "the inventory that keeps it went"

    def test_one_there_with_the_chains_unread_is_kept_and_named(
            self, tmp_path):
        """With the chains unread nothing tells whether a CD-ROM is built
        on it: left to what the snapshots recorded, it was decided by
        nothing, and the inventory that keeps it on a retry went too."""
        workdir, snaps = self._dirs(tmp_path)
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        seed = _qcow2(tmp_path / 'elsewhere' / 'seed.qcow2')
        t = _Teardown(workdir, disks=[snaps / f'{VM}.qcow2'], media=[seed],
                      records=[], memory_snapshot_dir=snaps, chains=None)

        t.update_remove()

        assert raw.exists()
        assert (f'left {raw} in place because the backing chains'
                in t.warnings)
        assert _inventories(tmp_path), "the inventory that keeps it went"

    @pytest.mark.parametrize("suffix", [".raw", ".raw.zst"])
    def test_a_symlink_there_keeps_the_recorded_image_it_names(
            self, tmp_path, suffix):
        """A symlink is no file a teardown unlinks, and its refusal holds
        for the file it names, which the snapshots recorded in the
        workdir."""
        workdir, snaps = self._dirs(tmp_path)
        target = _file(workdir / f'{VM}_snapshot_s1{suffix}')
        link = snaps / target.name
        link.symlink_to(target)
        t = _Teardown(workdir, disks=[snaps / f'{VM}.qcow2'], records=[],
                      memory_snapshot_dir=snaps, memory_images={
                          's1': str(workdir / f'{VM}_snapshot_s1.raw')})

        t.update_remove()

        assert target.exists() and link.is_symlink()
        assert f'left {link} in place because it is a symlink' in t.warnings
        assert _inventories(tmp_path), "the inventory that keeps it went"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches anything")
    def test_one_there_unrecorded_is_kept_when_an_identity_is_unread(
            self, tmp_path):
        """Left to what the snapshots recorded and recorded by none, it is
        kept as outside the workdirs, as before: so every protection later
        applied to what is admitted still holds it. Here the layer a CD-ROM
        is built on is named through a directory that cannot be searched,
        so whether that layer is this file cannot be told."""
        workdir, snaps = self._dirs(tmp_path)
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        seed = _qcow2(tmp_path / 'elsewhere' / 'seed.qcow2')
        locked = tmp_path / 'locked'
        locked.mkdir()
        alias = locked / 'base.raw'
        t = _Teardown(workdir, disks=[snaps / f'{VM}.qcow2'], media=[seed],
                      records=[], memory_snapshot_dir=snaps,
                      chains={str(seed): [str(seed), str(alias)]})
        locked.chmod(0)
        try:
            t.update_remove()
        finally:
            locked.chmod(0o755)

        assert raw.exists()
        assert (f'left {raw} in place because it is outside every cluster '
                f'workdir' in t.warnings)
        assert _inventories(tmp_path), "the inventory that keeps it went"


class TestMemoryImagesLeftOutside:
    """A memory image a snapshot recorded outside every cluster workdir and
    memory_snapshot_dir — one taken before the cluster's memory_snapshot_dir
    was changed or unset — is no file a teardown may remove, so it is kept;
    and named, since it is the guest's RAM and its domain is gone."""

    @staticmethod
    def _dirs(tmp_path):
        workdir, old = tmp_path / 'work', tmp_path / 'old-snaps'
        workdir.mkdir()
        old.mkdir()
        return workdir, old

    def test_one_outside_is_kept_and_named(self, tmp_path):
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(old / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(raw)})

        t.deprovision()

        assert not boot.exists()
        assert raw.exists()
        assert f"left {raw} in place because it is outside every cluster " \
               f"workdir and memory_snapshot_dir" in t.warnings
        assert "snapshot 's1'" in t.warnings

    def test_its_compressed_file_is_named_when_only_that_is_left(
            self, tmp_path):
        """libvirt keeps recording the .raw once compression left only the
        .raw.zst beside it."""
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = old / f'{VM}_snapshot_s1.raw'
        zst = _file(old / f'{VM}_snapshot_s1.raw.zst')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(raw)})

        t.deprovision()

        assert zst.exists()
        assert f"left {zst} in place" in t.warnings
        assert f"left {raw} in place" not in t.warnings

    def test_one_in_the_memory_snapshot_dir_goes_unnamed(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)})

        t.deprovision()

        assert not raw.exists()
        assert t.warnings == ''

    def test_one_kept_in_its_directory_is_not_called_outside(self, tmp_path):
        """Recorded under another spelling of the path, it is still in the
        memory_snapshot_dir: the teardown said why it kept it, and nothing
        may call it outside, or recorded by no snapshot."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        recorded = f'{snaps}/../{snaps.name}/{raw.name}'
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps, in_use={str(raw): OTHER},
                      memory_images={'s1': recorded})

        t.deprovision()

        assert raw.exists()
        assert t.warnings == f'{VM}: left {recorded} in place because ' \
                             f'domain {OTHER} uses it'

    def test_one_kept_and_listed_under_another_name_is_named_once(
            self, tmp_path):
        """Recorded through a symlink to the memory_snapshot_dir, it is
        listed there under its other name: one file, one warning."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        os.symlink(snaps, tmp_path / 'alias')
        recorded = str(tmp_path / 'alias' / raw.name)
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps, in_use={str(raw): OTHER},
                      memory_images={'s1': recorded})

        t.deprovision()

        assert raw.exists()
        assert t.warnings == f'{VM}: left {recorded} in place because ' \
                             f'domain {OTHER} uses it'

    @unless_root
    def test_a_recorded_path_that_cannot_be_resolved_hides_no_other_image(
            self, tmp_path):
        """``hidden/hop/../../memory`` under an unsearchable ``hidden``,
        with ``hop`` a symlink, is ``elsewhere/memory``: folded unread it
        named the image in the configured ``memory``, which no snapshot
        recorded, and that one went unnamed."""
        workdir, snaps = tmp_path / 'work', tmp_path / 'memory'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        listed = _file(snaps / f'{VM}_snapshot_s1.raw', b'unrecorded')
        (tmp_path / 'elsewhere' / 'a' / 'b').mkdir(parents=True)
        _file(tmp_path / 'elsewhere' / 'memory' / f'{VM}_snapshot_s1.raw')
        (tmp_path / 'hidden').mkdir()
        os.symlink(tmp_path / 'elsewhere' / 'a' / 'b',
                   tmp_path / 'hidden' / 'hop')
        recorded = f'{tmp_path}/hidden/hop/../../memory/{VM}_snapshot_s1.raw'
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps, memory_images={'s1': recorded})
        (tmp_path / 'hidden').chmod(0)
        try:
            t.deprovision()
        finally:
            (tmp_path / 'hidden').chmod(0o700)

        assert listed.read_bytes() == b'unrecorded'
        assert (f'left {listed} in place because none of its snapshots '
                f'recorded it') in t.warnings

    def test_one_file_listed_through_two_directories_is_named_once(
            self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        _file(snaps / f'{VM}_snapshot_s1.raw')
        os.symlink(snaps, tmp_path / 'alias')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps)
        t.mgr.config['clusters']['cluster_2'] = {
            'workdir': str(tmp_path / 'work2'),
            'memory_snapshot_dir': str(tmp_path / 'alias'), 'vms': {}}

        t.deprovision()

        assert t.warnings.count('none of its snapshots recorded it') == 1

    def test_two_recorded_names_of_one_file_are_named_once(self, tmp_path):
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(old / f'{VM}_snapshot_s1.raw')
        s2 = _link(s1, old / f'{VM}_snapshot_s2.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(s1), 's2': str(s2)})

        t.deprovision()

        assert t.warnings.count('outside every cluster workdir') == 1

    @unless_root
    def test_one_that_cannot_be_inspected_is_named_once(self, tmp_path):
        """Kept because it could not be inspected, it is not also named as
        maybe there — nor is its .raw.zst, nor either again for a second
        snapshot recording the same file."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        zst = f'{raw}.zst'
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw), 'again': str(raw)})
        snaps.chmod(0)
        try:
            t.deprovision()
        finally:
            snaps.chmod(0o700)

        warnings = [str(c.args[0])
                    for c in t.mgr.logger.warning.call_args_list]
        for path in (raw, zst):
            named = [w for w in warnings
                     if f'left {path} in place' in w
                     or f'whether {path} is still there' in w]
            assert len(named) == 1, named

    def test_one_already_gone_goes_unnamed(self, tmp_path):
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(old / f'{VM}_snapshot_s1.raw')})

        t.deprovision()

        assert t.warnings == ''

    @unless_root
    def test_one_that_cannot_be_looked_up_is_named_as_maybe_there(
            self, tmp_path):
        """Taken for absent, it was forgotten without a word."""
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(old / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_images={'s1': str(raw)})
        old.chmod(0)
        try:
            t.deprovision()
        finally:
            old.chmod(0o700)

        assert not boot.exists()
        assert raw.exists()
        assert f'could not tell whether {raw} is still there' in t.warnings
        assert "snapshot 's1'" in t.warnings

    def test_a_retry_names_it_from_the_saved_inventory(self, tmp_path):
        """The undefine drops the snapshot metadata it was read from."""
        workdir, old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(old / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      in_use={str(boot): OTHER},
                      memory_images={'s1': str(raw)})
        t.deprovision()
        assert boot.exists() and _saved(workdir).exists()

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.session.snapshot_memory_images.return_value = {}
        t.mgr.logger.reset_mock()

        t.deprovision()

        assert not boot.exists()
        assert f"left {raw} in place" in t.warnings

    def test_an_inventory_saved_before_they_were_recorded_is_read(
            self, tmp_path):
        workdir, _old = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[],
                      in_use={str(boot): OTHER})
        t.deprovision()
        saved = json.loads(_saved(workdir).read_text())
        del saved['memory_images']
        _saved(workdir).write_text(json.dumps(saved))

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()

        t.deprovision()

        assert not boot.exists()
        assert t.warnings == ''

    def test_snapshots_that_cannot_be_read_are_reported_and_it_goes_on(
            self, tmp_path):
        """Without them no memory image in a memory_snapshot_dir is known
        to be its own: those are kept and named, and the rest goes."""
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps)
        t.session.snapshot_memory_images.return_value = None

        t.deprovision()

        assert not boot.exists()
        assert raw.exists()
        assert 'could not read its snapshots' in t.warnings
        assert f'left {raw} in place because none of its snapshots ' \
               f'recorded it' in t.warnings


class TestMemoryImagesAnotherSnapshotRecords:
    """Neither its name nor this VM's own record makes a memory image this
    VM's alone: two domains' snapshots can record one path — V's snapshot
    ``replica_snapshot_s1`` and ``s1`` of V_snapshot_replica, in a
    memory_snapshot_dir their clusters share. What every other domain's
    snapshots record (``LibVirtSession.snapshot_files_in_use``) is kept,
    by path or identity; asked only when a memory image would go."""

    REPLICA = f'{VM}_snapshot_replica'

    @staticmethod
    def _dirs(tmp_path):
        workdir, snaps = tmp_path / 'work', tmp_path / 'snaps'
        workdir.mkdir()
        snaps.mkdir()
        return workdir, snaps

    def test_one_another_domains_snapshot_records_too_is_kept(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        shared = _file(snaps / f'{VM}_snapshot_replica_snapshot_s1.raw',
                       b'replica RAM')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'replica_snapshot_s1': str(shared)},
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {str(shared): self.REPLICA}))

        t.deprovision()

        assert not boot.exists()
        assert shared.read_bytes() == b'replica RAM'
        assert (f'left {shared} in place because a snapshot of domain '
                f'{self.REPLICA} records it') in t.warnings
        # no disk_snapshot_dir: the memory images alone, as before
        t.session.snapshot_files_in_use.assert_called_once_with(
            overlays_too=False)

    def test_one_recorded_there_under_another_name_is_kept(self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw', b'RAM')
        other = _link(raw, tmp_path / 'elsewhere' / 'theirs.raw')
        recorded = disk_cleanup.FilesInUse({str(other): OTHER})
        st = os.stat(other)
        recorded.identities[(st.st_dev, st.st_ino)] = OTHER
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)}, recorded_in_use=recorded)

        t.deprovision()

        assert raw.read_bytes() == b'RAM'
        assert f'domain {OTHER} records it' in t.warnings

    def test_a_memory_file_in_its_workdir_another_snapshot_records_is_kept(
            self, tmp_path):
        """Removed there by its name: a workdir two clusters share holds
        both VMs' images."""
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        shared = _file(workdir / f'{VM}_snapshot_replica_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {str(shared): self.REPLICA}))

        t.deprovision()

        assert not boot.exists()
        assert shared.exists()

    def test_when_other_snapshots_cannot_be_read_its_memory_images_are_kept(
            self, tmp_path):
        workdir, snaps = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[boot], records=[],
                      memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)})
        t.session.snapshot_files_in_use.return_value = None

        t.deprovision()

        assert not boot.exists()
        assert raw.exists()
        assert (f'left {raw} in place because whether a snapshot of another '
                f'domain records it could not be checked') in t.warnings

    def test_without_a_memory_image_to_remove_none_is_read(self, tmp_path):
        workdir = tmp_path / 'work'
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[])

        t.deprovision()

        assert not boot.exists()
        t.session.snapshot_files_in_use.assert_not_called()


class TestOverlaysInADiskSnapshotDir:
    """A cluster's ``disk_snapshot_dir`` holds the overlays ``snapshot take``
    created there, under the names libvirt gives them beside their disks:
    ``<vm>.<snapshot>`` for the boot disk, ``<vm>_<disk>.<snapshot>`` for a
    data disk. Nothing there is the VM's by its name: every cluster's is
    one, and another VM's full name can begin with this one's and a dot. A
    teardown removes the boot disk's overlays libvirt names as the VM's —
    its disks, the layers below them, the overlays its snapshots recorded —
    and a data disk's only as a layer of a chain proven the VM's own; a
    memory image there is decided by what its snapshots recorded, as in a
    memory_snapshot_dir."""

    PATHS = pytest.mark.parametrize("path", ["deprovision", "update_remove"])

    @staticmethod
    def _dirs(tmp_path):
        workdir, ov = tmp_path / 'work', tmp_path / 'ov'
        workdir.mkdir()
        ov.mkdir()
        return workdir, ov

    def test_one_the_vm_attaches_as_media_there_is_kept_and_named(
            self, tmp_path):
        """``update`` lists the directory of the vm's disks. Left there to
        what libvirt names as the vm's, a CD-ROM under the vm's name is
        kept first: with the chains unread, nothing else would name it, and
        with nothing kept the inventory saying what it is would go too."""
        workdir, ov = self._dirs(tmp_path)
        iso = _file(ov / f'{VM}.install.iso')
        s1 = ov / f'{VM}.s1'                  # already gone
        t = _Teardown(workdir, disks=[s1], media=[iso], records=[],
                      disk_snapshot_dir=ov, chains=None)

        t.update_remove()

        assert iso.exists()
        assert str(iso) in t.warnings and 'CD-ROM' in t.warnings

    def test_one_there_with_the_chains_unread_is_kept_and_named(
            self, tmp_path):
        """With the chains unread nothing tells whether a CD-ROM is built
        on a file there: left to what libvirt names as the vm's, it was
        decided by nothing, and the inventory went too."""
        workdir, ov = self._dirs(tmp_path)
        base = _file(ov / f'{VM}.base.qcow2')
        seed = _qcow2(tmp_path / 'elsewhere' / 'seed.qcow2')
        t = _Teardown(workdir, disks=[ov / f'{VM}.s1'], media=[seed],
                      records=[], disk_snapshot_dir=ov, chains=None)

        t.update_remove()

        assert base.exists()
        assert (f'left {base} in place because the backing chains'
                in t.warnings)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches anything")
    def test_one_there_libvirt_does_not_name_is_kept_when_an_identity_is_unread(
            self, tmp_path):
        """Left to what libvirt names as the vm's and not named, a file
        there stays untouched without a word. But with the layer a CD-ROM
        is built on named through a directory that cannot be searched,
        whether that layer is this file cannot be told: it is kept, and
        the inventory stays."""
        workdir, ov = self._dirs(tmp_path)
        base = _file(ov / f'{VM}.base.qcow2')
        seed = _qcow2(tmp_path / 'elsewhere' / 'seed.qcow2')
        locked = tmp_path / 'locked'
        locked.mkdir()
        alias = locked / 'base.qcow2'
        t = _Teardown(workdir, disks=[ov / f'{VM}.s1'], media=[seed],
                      records=[], disk_snapshot_dir=ov,
                      chains={str(seed): [str(seed), str(alias)]})
        locked.chmod(0)
        try:
            t.update_remove()
        finally:
            locked.chmod(0o755)

        assert base.exists()
        assert (f'left {base} in place because the identity of {alias}'
                in t.warnings)
        assert _inventories(tmp_path), "the inventory that keeps it went"

    def test_a_symlink_there_keeps_the_file_it_names(self, tmp_path):
        """A symlink is no file a teardown unlinks, and its refusal holds
        for the file it names, as anywhere else."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        link = ov / f'{VM}.extra'
        link.symlink_to(boot)
        t = _Teardown(workdir, disks=[boot, ov / f'{VM}.s1'], records=[],
                      disk_snapshot_dir=ov)

        t.update_remove()

        assert boot.exists() and link.is_symlink()
        assert f'left {link} in place because it is a symlink' in t.warnings

    @needs_qemu_img
    @PATHS
    def test_after_a_restore_a_data_disks_overlays_there_go_with_it(
            self, tmp_path, path):
        """take s1, take s2, restore s1: libvirt puts each disk on a new
        overlay beside its snapshot-time source, and s1 and s2 keep
        recording theirs. Those of the data disk only its snapshots record
        are built on its base: the vm's own, they go with it."""
        workdir, ov = self._dirs(tmp_path)
        boot = _image(workdir / f'{VM}.qcow2')
        data = _image(workdir / f'{VM}_disk01.qcow2')
        b1 = _image(ov / f'{VM}.s1', boot)
        b2 = _image(ov / f'{VM}.s2', b1)
        d1 = _image(ov / f'{VM}_disk01.s1', data)
        d2 = _image(ov / f'{VM}_disk01.s2', d1)
        live_boot = _image(workdir / f'{VM}.1785187648', boot)
        live_data = _image(workdir / f'{VM}_disk01.1785187648', data)
        t = _Teardown(workdir, disks=[live_boot, live_data],
                      disk_snapshot_dir=ov, records=[_record('disk01', data)],
                      overlays={'s1': [str(b1), str(d1)],
                                's2': [str(b2), str(d2)]})
        _production_chains(t)

        if path == "deprovision":
            t.deprovision([{'name': 'disk01'}])
        else:
            t.update_remove()

        assert sorted(p.name for p in workdir.iterdir()) == []
        assert sorted(p.name for p in ov.iterdir()) == []
        assert t.warnings == ''

    @needs_qemu_img
    @PATHS
    def test_the_layout_a_real_restore_leaves_goes(self, tmp_path, path):
        """As libvirt 10.10 left it on a real VM: take s0 beside the disks,
        take s1 and s2 into the disk_snapshot_dir, restore s1. Each disk is
        then on a new overlay on its s0, and s1 and s2 record theirs, built
        on that s0 too."""
        workdir, ov = self._dirs(tmp_path)
        disks = {}
        for stem in (VM, f'{VM}_disk01'):
            base = _image(workdir / f'{stem}.qcow2')
            s0 = _image(workdir / f'{stem}.s0', base)
            s1 = _image(ov / f'{stem}.s1', s0)
            s2 = _image(ov / f'{stem}.s2', s1)
            live = _image(workdir / f'{stem}.1793407690', s0)
            disks[stem] = (base, s0, s1, s2, live)
        boot, data = disks[VM], disks[f'{VM}_disk01']
        t = _Teardown(workdir, disks=[boot[4], data[4]],
                      disk_snapshot_dir=ov, records=[_record('disk01', data[0])],
                      overlays={'s0': [str(boot[1]), str(data[1])],
                                's1': [str(boot[2]), str(data[2])],
                                's2': [str(boot[3]), str(data[3])]})
        _production_chains(t)

        if path == "deprovision":
            t.deprovision([{'name': 'disk01'}])
        else:
            t.update_remove()

        assert sorted(p.name for p in workdir.iterdir()) == []
        assert sorted(p.name for p in ov.iterdir()) == []
        assert t.warnings == ''

    @needs_qemu_img
    @pytest.mark.parametrize("layer", ["misnamed", "elsewhere"])
    def test_a_data_disks_overlay_not_proven_its_own_keeps_the_disk(
            self, tmp_path, layer):
        """An overlay only its snapshots record, built on the data disk's
        base, goes with it only as a layer of its own chain would: named
        for the disk, in the base's directory or a disk_snapshot_dir."""
        workdir, ov = self._dirs(tmp_path)
        boot = _image(workdir / f'{VM}.qcow2')
        data = _image(workdir / f'{VM}_disk01.qcow2')
        d1 = _image((ov / f'{VM}_extra.s1') if layer == "misnamed"
                    else (tmp_path / 'other' / f'{VM}_disk01.s1'), data)
        live_data = _image(workdir / f'{VM}_disk01.1785187648', data)
        t = _Teardown(workdir, disks=[boot, live_data],
                      disk_snapshot_dir=ov, records=[_record('disk01', data)],
                      overlays={'s1': [str(d1)]})
        _production_chains(t)

        t.deprovision([{'name': 'disk01'}])

        assert data.exists() and live_data.exists() and d1.exists()
        assert f'left {data} in place because' in t.warnings

    @PATHS
    def test_the_boot_disks_overlays_there_go_with_its_base(self, tmp_path,
                                                            path):
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s2], records=[], disk_snapshot_dir=ov,
                      chains={str(s2): [str(s2), str(s1), str(base)]})

        getattr(t, path)()

        assert not (base.exists() or s1.exists() or s2.exists())
        assert ov.is_dir() and list(ov.iterdir()) == []
        assert t.warnings == ''

    @PATHS
    def test_a_data_disks_overlays_there_go_with_its_chain(self, tmp_path,
                                                           path):
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(workdir / f'{VM}_disk01.qcow2')
        s1, s2 = _file(ov / f'{VM}_disk01.s1'), _file(ov / f'{VM}_disk01.s2')
        t = _Teardown(workdir, disks=[boot, s2], disk_snapshot_dir=ov,
                      records=[_record('disk01', data)],
                      chains={str(s2): [str(s2), str(s1), str(data)]})

        getattr(t, path)()

        assert not any(p.exists() for p in (boot, data, s1, s2))
        assert list(ov.iterdir()) == []
        assert t.warnings == ''

    @pytest.mark.parametrize("scan", ["records it", "cannot be read"])
    def test_a_data_disks_overlay_another_snapshot_records_is_kept(
            self, tmp_path, scan):
        """Admitted as a layer of the data disk's chain, it is asked
        about as everything from a disk_snapshot_dir is."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(workdir / f'{VM}_disk01.qcow2')
        s1 = _file(ov / f'{VM}_disk01.s1')
        t = _Teardown(workdir, disks=[boot, s1], disk_snapshot_dir=ov,
                      records=[_record('disk01', data)],
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {os.path.realpath(s1): OTHER}),
                      chains={str(s1): [str(s1), str(data)]})
        if scan == "cannot be read":
            t.session.snapshot_files_in_use.return_value = None

        t.deprovision()

        assert s1.exists() and data.exists()
        # with a disk_snapshot_dir set, a scan that cannot be read keeps
        # everything, the boot disk in the workdir too
        assert boot.exists() == (scan == "cannot be read")
        assert f'left {s1} in place' in t.warnings

    @PATHS
    def test_unset_they_are_kept_as_before(self, tmp_path, path):
        """Not a cluster's disk_snapshot_dir, the directory is like any
        other outside the workdirs: nothing there is removed, so neither is
        the base they are built on."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[head], records=[],
                      chains={str(head): [str(head), str(base)]})

        getattr(t, path)()

        assert base.exists() and head.exists()
        # named by the route that found it: the base in the workdir a
        # deprovision looks in, the head where update finds the disk
        named = base if path == 'deprovision' else head
        assert f'left {named} in place' in t.warnings

    @pytest.mark.parametrize("snapshot_dir", ["unset", "set"])
    def test_the_directory_of_an_image_it_is_built_on_is_not_swept(
            self, tmp_path, snapshot_dir):
        """Built on a template in another cluster's workdir, update looks
        there for nothing under its name: ``<vm>.other.s1`` there is VM
        ``<vm>.other``'s."""
        workdir, ov = self._dirs(tmp_path)
        other = tmp_path / 'other'
        template = _qcow2(other / 'template.qcow2')
        stray = _file(other / f'{VM}.other.s1')
        boot = _qcow2(workdir / f'{VM}.qcow2')
        t = _Teardown(workdir, disks=[boot], records=[],
                      disk_snapshot_dir=ov if snapshot_dir == "set" else None,
                      chains={str(boot): [str(boot), str(template)]})
        t.mgr.config['clusters']['cluster_2'] = {'workdir': str(other)}

        t.update_remove()

        assert stray.exists() and template.exists()

    @PATHS
    def test_a_layer_under_its_name_another_snapshot_records_is_kept(
            self, tmp_path, path):
        """Built on ``<vm>.other.s1`` in another cluster's workdir, an
        inactive overlay of VM ``<vm>.other`` that its snapshot records:
        under this VM's name and in its chain, but not its alone."""
        workdir, ov = self._dirs(tmp_path)
        other = tmp_path / 'other'
        lower = _qcow2(other / f'{VM}.other.s1')
        s2 = _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s2], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]},
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {os.path.realpath(lower): f'{VM}.other'}),
                      chains={str(s2): [str(s2), str(lower)]})
        t.mgr.config['clusters']['cluster_2'] = {'workdir': str(other)}

        getattr(t, path)()

        assert lower.exists() and s2.exists()

    @PATHS
    def test_nothing_else_of_the_vms_there_is_a_candidate(self, tmp_path,
                                                          path):
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        kept = [_file(ov / f'{VM}_snapshot_s1.raw'),
                _file(ov / f'{VM}_disk01.s1'),
                _file(ov / f'{VM}x.s1'),
                _file(ov / f'{OTHER}.s1')]
        t = _Teardown(workdir, disks=[boot], records=[], disk_snapshot_dir=ov)

        getattr(t, path)()

        assert not boot.exists()
        assert all(p.exists() for p in kept)
        assert t.warnings == ''

    @PATHS
    def test_another_vms_files_there_under_its_name_are_kept(self, tmp_path,
                                                             path):
        """VM ``<vm>.other``'s overlay and memory image begin with this
        VM's full name and a dot, and so does a file no snapshot made."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(ov / f'{VM}.s1')
        foreign = [_file(ov / f'{VM}.other.s1'),
                   _file(ov / f'{VM}.other_snapshot_s1.raw'),
                   _qcow2(ov / f'{VM}.qcow2')]
        t = _Teardown(workdir, disks=[head], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(head)]},
                      chains={str(head): [str(head), str(base)]})

        getattr(t, path)()

        assert not (base.exists() or head.exists())
        assert all(p.exists() for p in foreign)
        assert t.warnings == ''

    @PATHS
    def test_an_overlay_only_its_snapshots_record_goes_too(self, tmp_path,
                                                           path):
        """Reverted to ``s1``, the VM no longer runs on ``s2``'s overlay,
        but its snapshot ``s2`` records it."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)], 's2': [str(s2)]},
                      chains={str(s1): [str(s1), str(base)]})

        getattr(t, path)()

        assert not any(p.exists() for p in (base, s1, s2))
        assert t.warnings == ''

    @PATHS
    def test_snapshots_that_cannot_be_read_keep_what_only_they_record(
            self, tmp_path, path):
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays=None,
                      chains={str(s1): [str(s1), str(base)]})

        getattr(t, path)()

        # one only they record can be built on any of its files: nothing in
        # a disk_snapshot_dir goes, nor what that is built on
        assert all(p.exists() for p in (base, s1, s2))
        assert 'could not read the overlays its snapshots recorded' in (
            t.warnings)

    @PATHS
    def test_snapshots_that_cannot_be_read_keep_the_disk_the_vm_is_on(
            self, tmp_path, path):
        """The domain on its base, and an overlay there no disk is on but
        a snapshot may record, built on that base: with the snapshots
        unread, nothing tells, so the base is kept too."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[base], records=[], disk_snapshot_dir=ov,
                      overlays=None)

        getattr(t, path)()

        assert base.exists() and s1.exists()
        assert f'left {base} in place because' in t.warnings
        assert _inventories(tmp_path), "the inventory that keeps it went"

    def test_a_retry_after_the_snapshots_could_not_be_read_keeps_the_disk(
            self, tmp_path):
        """What the first attempt could not read cannot be read again: the
        domain is gone, and its snapshots with it."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[base], records=[], disk_snapshot_dir=ov,
                      overlays=None)
        t.deprovision()
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        t.deprovision()

        assert base.exists() and s1.exists()
        assert f'left {base} in place because' in t.warnings
        assert _inventories(tmp_path)

    def test_one_another_domains_snapshot_records_is_kept(self, tmp_path):
        """VM ``<vm>`` taking ``x.s1`` and VM ``<vm>.x`` taking ``s1`` name
        one overlay: one another domain's snapshot records is not this
        VM's alone."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, shared = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.x.s1')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)], 'x.s1': [str(shared)]},
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {os.path.realpath(shared): f'{VM}.x'}),
                      chains={str(s1): [str(s1), str(base)]})

        t.deprovision()

        assert shared.exists()
        assert not (base.exists() or s1.exists())
        assert f'a snapshot of domain {VM}.x records it' in t.warnings
        t.session.snapshot_files_in_use.assert_called_once_with(
            overlays_too=True)

    def test_a_layer_another_domains_snapshot_records_keeps_its_base(
            self, tmp_path):
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)]},
                      recorded_in_use=disk_cleanup.FilesInUse(
                          {os.path.realpath(s1): OTHER}),
                      chains={str(s1): [str(s1), str(base)]})

        t.deprovision()

        assert s1.exists() and base.exists()
        assert f'a snapshot of domain {OTHER} records it' in t.warnings

    @PATHS
    def test_a_data_disks_overlay_only_a_snapshot_records_is_kept(
            self, tmp_path, path):
        """A data disk's files go only as a chain proven its own."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(workdir / f'{VM}_disk01.qcow2')
        s2 = _file(ov / f'{VM}_disk01.s2')
        t = _Teardown(workdir, disks=[boot, data], disk_snapshot_dir=ov,
                      records=[_record('disk01', data)],
                      overlays={'s2': [str(s2)]})

        getattr(t, path)()

        assert not (boot.exists() or data.exists())
        assert s2.exists()

    def _built_on_the_attached_one(self, tmp_path, **kw):
        """``s2`` -> ``s1`` -> base, the VM attached at ``s1``: ``s2`` known
        only from its snapshot."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)], 's2': [str(s2)]}, **kw)
        t.session.backing_chains.side_effect = _live(
            {s1: [s1, base], s2: [s2, s1, base]})
        return t, (s2, s1, base)

    def test_one_only_a_snapshot_records_keeps_what_it_is_built_on(
            self, tmp_path):
        """Kept as another domain's, ``s2`` still needs ``s1`` and the
        base: the chains of the overlays its snapshots recorded are read
        too."""
        t, files = self._built_on_the_attached_one(tmp_path)
        s2 = files[0]
        t.session.snapshot_files_in_use.return_value = (
            disk_cleanup.FilesInUse({os.path.realpath(s2): OTHER}))

        t.deprovision()

        assert all(p.exists() for p in files)

    def test_one_only_a_snapshot_records_replaced_since_keeps_its_chain(
            self, tmp_path):
        t, (s2, s1, base) = self._built_on_the_attached_one(tmp_path)
        remove = disk_cleanup.remove_vm_storage

        def replaced_first(*args, **kwargs):
            s2.rename(tmp_path / 'replaced')
            _file(s2, b'replacement')
            return remove(*args, **kwargs)

        with patch('boxman.providers.libvirt.vm_teardown.remove_vm_storage',
                   side_effect=replaced_first):
            t.deprovision()

        assert s2.read_bytes() == b'replacement'
        assert s1.exists() and base.exists()

    def test_a_retry_reads_their_chains_again(self, tmp_path):
        t, files = self._built_on_the_attached_one(tmp_path)
        s2 = files[0]
        t.session.snapshot_files_in_use.return_value = (
            disk_cleanup.FilesInUse({os.path.realpath(s2): OTHER}))
        t.deprovision()
        assert all(p.exists() for p in files)

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert all(p.exists() for p in files)

        t.session.snapshot_files_in_use.return_value = (
            disk_cleanup.FilesInUse())
        t.deprovision()

        assert not any(p.exists() for p in files)

    def test_a_retry_keeps_what_a_layer_of_one_gone_since_is_built_on(
            self, tmp_path):
        """``s2`` -> ``middle`` -> ``s1`` -> base, the first attempt
        interrupted once ``s2`` went: the retry no longer finds ``s2``, but
        a ``middle`` replaced since still needs ``s1`` and the base, as
        the chain saved with the inventory shows."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        middle = _file(workdir / f'{VM}.middle')
        s2 = _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], middle: [middle, s1, base],
            s2: [s2, middle, s1, base]})
        TestRetriedTeardown._interrupt_at(t, middle)
        assert not s2.exists() and middle.exists()
        middle.rename(tmp_path / 'replaced')
        _file(middle, b'replacement')

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert middle.read_bytes() == b'replacement'
        assert s1.exists() and base.exists()

    def test_a_retry_after_their_chains_could_not_be_read_keeps_everything(
            self, tmp_path):
        """Nothing saved says what ``middle`` is built on once ``s2`` is
        gone: unknown, not nothing."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        middle = _file(workdir / f'{VM}.middle')
        s2 = _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]})
        live = _live({s1: [s1, base], middle: [middle, s1, base],
                      s2: [s2, middle, s1, base]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(s2) in map(str, sources)
            else live(sources))
        t.deprovision()
        assert all(p.exists() for p in (base, s1, middle, s2))
        s2.unlink()
        middle.rename(tmp_path / 'replaced')
        _file(middle, b'replacement')

        t.session.backing_chains.side_effect = live
        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert middle.read_bytes() == b'replacement'
        assert s1.exists() and base.exists()

    def test_a_retry_is_not_held_up_by_one_gone_before_it_began(
            self, tmp_path):
        """Recorded, but already gone when the teardown first looked: it
        held nothing up then, and holds nothing up now."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s9': [str(ov / f'{VM}.s9')]})
        t.session.backing_chains.side_effect = _live({s1: [s1, base]})
        TestRetriedTeardown._interrupt_at(t, s1)

        t.session.vm_storage_devices.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert not (s1.exists() or base.exists())

    def test_a_retry_keeps_everything_once_one_gone_at_first_is_back(
            self, tmp_path):
        """``s2`` was not there at first, so it was saved as built on
        nothing; back since, on ``middle``: not what the first attempt
        decided with, so what depends on what cannot be told."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        middle = _file(workdir / f'{VM}.middle')
        s2 = ov / f'{VM}.s2'
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]},
                      in_use={str(base): OTHER, str(middle): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], middle: [middle, s1, base],
            s2: [s2, middle, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, middle))
        _file(s2)

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert all(p.exists() for p in (base, s1, middle, s2))
        assert (f'{s2}, an overlay a snapshot of it recorded, was not there '
                f'when its teardown began, and was built on {middle} -> {s1} '
                f'-> {base} at a retry') in t.warnings

    def test_one_its_snapshots_record_on_its_chain_goes_with_it(
            self, tmp_path):
        """A data disk's inactive overlay only its snapshots record, built
        on the disk's chain, named for it, in a disk_snapshot_dir, is its
        own as the layers of that chain are: it goes with the disk. One not
        shown its own keeps that chain
        (test_a_data_disks_overlay_not_proven_its_own_keeps_the_disk)."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(workdir / f'{VM}_disk01.qcow2')
        s1 = _file(ov / f'{VM}_disk01.s1')
        s2 = _file(ov / f'{VM}_disk01.s2')
        t = _Teardown(workdir, disks=[boot, s1], disk_snapshot_dir=ov,
                      records=[_record('disk01', data)],
                      overlays={'s2': [str(s2)]})
        t.session.backing_chains.side_effect = _live(
            {s1: [s1, data], s2: [s2, s1, data]})

        t.deprovision()

        assert not any(p.exists() for p in (boot, s2, s1, data))
        assert t.warnings == ''

    def test_a_retry_rewrites_no_saved_chain_and_no_locator(self, tmp_path):
        """A retry saves that a chain changed, and nothing it read: the
        chains saved stay those the first attempt decided with; and one
        that found its inventory without a locator, through a workdir
        spelled ``link/..``, records none."""
        work = tmp_path / 'work'
        (work / 'child').mkdir(parents=True)
        os.symlink(work / 'child', tmp_path / 'link')
        ov = tmp_path / 'ov'
        ov.mkdir()
        boot = _qcow2(work / f'{VM}.qcow2')
        s2 = ov / f'{VM}.s2'
        t = _Teardown(work, disks=[boot], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]}, in_use={str(boot): OTHER})
        t.session.backing_chains.side_effect = _live({s2: [s2, boot]})
        t.deprovision()
        saved = json.loads(_saved(work).read_text())
        locator = config_cache.teardown_locator_dir()
        for name in os.listdir(locator):
            os.unlink(os.path.join(locator, name))
        _file(s2)
        spelled = os.path.join(tmp_path, 'link', os.pardir)
        t.workdir = spelled
        t.mgr.config['clusters']['cluster_1']['workdir'] = spelled
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        t.deprovision()
        t.deprovision()

        assert boot.exists() and s2.exists()
        after = json.loads(_saved(work).read_text())
        assert after.pop('overlay_chains_changed').startswith(f'{s2}, ')
        assert saved.pop('overlay_chains_changed') is None
        assert after == saved
        assert os.listdir(locator) == []

    def test_a_retry_keeps_what_was_under_one_replaced_since(self, tmp_path):
        """``s2`` -> ``middle`` -> ``s1`` -> base, ``middle`` in a
        directory no rule removes from: ``s2`` replaced since by a
        standalone image no longer says what ``middle`` needs, its saved
        chain still does."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        middle = _file(tmp_path / 'unmanaged' / 'middle.qcow2')
        s2 = _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], middle: [middle, s1, base],
            s2: [s2, middle, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, middle, s2))
        s2.rename(tmp_path / 'old-s2')
        _file(s2, b'standalone')

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], middle: [middle, s1, base], s2: [s2]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()
        assert all(p.exists() for p in (base, s1, middle))
        # and the next one still knows, s2 gone or not
        s2.unlink()
        t.deprovision()

        assert all(p.exists() for p in (base, s1, middle))

    @pytest.mark.parametrize("head", ["still there", "gone"])
    def test_a_retry_keeps_a_tail_detached_from_what_is_left(self, tmp_path,
                                                             head):
        """``h`` -> ``m1`` -> ``m2`` -> ``s1`` -> base, ``m1`` and ``m2``
        where nothing is removed from, ``m1`` rebased onto nothing since:
        ``m2`` still needs ``s1`` and the base, as the saved chain says."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m1 = _file(tmp_path / 'unmanaged' / 'm1.qcow2')
        m2 = _file(tmp_path / 'unmanaged' / 'm2.qcow2')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2, s1, base], m1: [m1, m2, s1, base],
            h: [h, m1, m2, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m1, m2, h))
        if head == "gone":
            h.unlink()

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2, s1, base], m1: [m1], h: [h, m1]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m2))

    def test_a_retry_counts_a_saved_chain_as_it_was_saved(self, tmp_path):
        """``m2`` rebased onto nothing since: what stood on ``s1`` when
        the chain was saved is not known to stand on nothing now."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m2 = _file(tmp_path / 'unmanaged' / 'm2.qcow2')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2, s1, base], h: [h, m2, s1, base]})
        t.deprovision()

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2], h: [h, m2]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m2))

    def test_a_retry_that_cannot_read_what_is_left_of_one_keeps_everything(
            self, tmp_path):
        """``g`` -> ``g-below``, ``g`` gone since: the chain of what is left
        of it cannot be read this time, which keeps everything; read again,
        it agrees with the saved one, and the next retry finishes."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        g = _file(ov / f'{VM}.g')
        g_below = _file(tmp_path / 'unmanaged' / 'g-below.qcow2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'g': [str(g)]}, in_use={str(base): OTHER})
        live = _live({s1: [s1, base], g: [g, g_below]})
        t.session.backing_chains.side_effect = live
        t.deprovision()
        assert all(p.exists() for p in (base, s1, g, g_below))
        g.unlink()

        t.session.backing_chains.side_effect = (
            lambda sources: None if str(g_below) in map(str, sources)
            else live(sources))
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()
        assert all(p.exists() for p in (base, s1, g_below))

        t.session.backing_chains.side_effect = live
        t.deprovision()

        assert not (s1.exists() or base.exists())
        assert g_below.exists()

    def test_their_chains_that_cannot_be_read_keep_everything(self, tmp_path):
        t, files = self._built_on_the_attached_one(tmp_path)
        s2 = files[0]
        live = t.session.backing_chains.side_effect
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(s2) in map(str, sources)
            else live(sources))

        t.deprovision()

        assert all(p.exists() for p in files)
        assert 'could not be read' in t.warnings

    def test_a_retry_removes_what_its_snapshots_recorded(self, tmp_path):
        """Undefined, the domain's snapshots are gone: the retry decides
        with what the first attempt saved."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)], 's2': [str(s2)]})
        t.session.backing_chains.side_effect = _live(
            {s1: [s1, base]})
        TestRetriedTeardown._interrupt_at(t, s2)
        assert s2.exists()

        t.session.vm_storage_devices.return_value = None
        t.session.snapshot_overlay_files.return_value = None
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert not any(p.exists() for p in (base, s1, s2))
        assert t.warnings == ''

    @staticmethod
    def _through_dotdot(tmp_path):
        """A disk_snapshot_dir spelled ``link/..``: the parent of where
        ``link`` points, ``overlays`` — not ``tmp_path``, which folding the
        spelling as text gives."""
        (tmp_path / 'overlays' / 'child').mkdir(parents=True)
        os.symlink(tmp_path / 'overlays' / 'child', tmp_path / 'link')
        return os.path.join(tmp_path, 'link', os.pardir)

    @PATHS
    def test_one_spelled_through_a_symlink_and_dotdot(self, tmp_path, path):
        workdir = tmp_path / 'work'
        workdir.mkdir()
        ov = self._through_dotdot(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(tmp_path / 'overlays' / f'{VM}.s1')
        named = os.path.join(ov, f'{VM}.s1')   # as the take named it
        t = _Teardown(workdir, disks=[named], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [named]},
                      chains={named: [named, str(base)]})

        getattr(t, path)()

        assert not (head.exists() or base.exists())
        assert t.warnings == ''

    def test_one_there_replaced_since_keeps_its_base(self, tmp_path):
        """Spelled through ``link/..`` too, an overlay replaced after the
        capture is put back, and so is everything below it (#257)."""
        workdir = tmp_path / 'work'
        workdir.mkdir()
        ov = self._through_dotdot(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(tmp_path / 'overlays' / f'{VM}.s1')
        named = os.path.join(ov, f'{VM}.s1')
        t = _Teardown(workdir, disks=[named], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [named]},
                      chains={named: [named, str(base)]})
        remove = disk_cleanup.remove_vm_storage

        def replaced_first(*args, **kwargs):
            # moved away, not unlinked: its inode number stays taken
            head.rename(tmp_path / 'replaced')
            _file(head, b'replacement')
            return remove(*args, **kwargs)

        with patch('boxman.providers.libvirt.vm_teardown.remove_vm_storage',
                   side_effect=replaced_first):
            t.deprovision()

        assert head.read_bytes() == b'replacement' and base.exists()
        assert 'replaced after the vm was inspected' in t.warnings

    def test_an_inventory_saved_before_they_were_recorded_admits_nothing(
            self, tmp_path):
        """Read, but it cannot tell what is built on the files there: one
        only a snapshot recorded can be, on any of them."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(s1)], 's2': [str(s2)]},
                      in_use={str(base): OTHER, str(s2): OTHER})
        t.session.backing_chains.side_effect = _live({s1: [s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, s2))
        saved = json.loads(_saved(ov).read_text())
        assert saved['overlays'] == {'s1': [str(s1)], 's2': [str(s2)]}
        del saved['overlays']
        _saved(ov).write_text(json.dumps(saved))

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert all(p.exists() for p in (base, s1, s2))

    @pytest.mark.parametrize("saved_by", ["an earlier version",
                                          "a capture with it unset"])
    def test_a_retry_with_it_newly_set_admits_nothing_there(self, tmp_path,
                                                            saved_by):
        """Saved knowing nothing of its snapshots' overlays, an inventory
        retried after a disk_snapshot_dir is set cannot tell what is built
        on the files there: they stay, and so does what they are built
        on, as the inventory's own version kept them."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        t = _Teardown(workdir, disks=[s1], records=[],
                      in_use={str(base): OTHER},
                      chains={str(s1): [str(s1), str(base)]})
        t.deprovision()
        assert base.exists() and s1.exists()
        saved = json.loads(_saved(ov).read_text())
        if saved_by == "an earlier version":
            for key in ("overlays", "overlay_chains"):
                saved.pop(key, None)
        else:
            assert saved['overlays'] is None
        _saved(ov).write_text(json.dumps(saved))

        t.mgr.config['clusters']['cluster_1']['disk_snapshot_dir'] = str(ov)
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()

        assert base.exists() and s1.exists()

    def test_a_retry_with_it_newly_set_keeps_a_data_disks_chain_there(
            self, tmp_path):
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        data = _file(workdir / f'{VM}_disk01.qcow2')
        s1 = _file(ov / f'{VM}_disk01.s1')
        t = _Teardown(workdir, disks=[boot, s1],
                      records=[_record('disk01', data)],
                      in_use={str(boot): OTHER},
                      chains={str(s1): [str(s1), str(data)]})
        t.deprovision()
        assert all(p.exists() for p in (boot, data, s1))

        t.mgr.config['clusters']['cluster_1']['disk_snapshot_dir'] = str(ov)
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()

        assert not boot.exists()
        assert data.exists() and s1.exists()

    def test_a_symlink_under_its_name_there_is_kept(self, tmp_path):
        """One its snapshot recorded included."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        target = _file(tmp_path / 'precious.qcow2', b'precious')
        link = ov / f'{VM}.s1'
        os.symlink(target, link)
        t = _Teardown(workdir, disks=[boot], records=[], disk_snapshot_dir=ov,
                      overlays={'s1': [str(link)]})

        t.deprovision()

        assert not boot.exists()
        assert os.path.islink(link) and target.read_bytes() == b'precious'
        assert f'left {link} in place' in t.warnings

    def test_one_another_domain_uses_keeps_the_whole_chain(self, tmp_path):
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s2], records=[], disk_snapshot_dir=ov,
                      chains={str(s2): [str(s2), str(s1), str(base)]},
                      in_use={os.path.realpath(s1): OTHER})

        t.deprovision()

        assert base.exists() and s1.exists() and s2.exists()
        assert f'domain {OTHER} uses it' in t.warnings

    @PATHS
    def test_one_directory_for_both_overlays_and_memory_images(self, tmp_path,
                                                               path):
        """One ``snapshot_dir`` for both, as a conf may set: the overlays go
        as the boot disk's family, the memory image as one its snapshot
        recorded — never refused first by its name."""
        workdir, snaps = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(snaps / f'{VM}.s1')
        raw = _file(snaps / f'{VM}_snapshot_s1.raw')
        t = _Teardown(workdir, disks=[head], records=[],
                      disk_snapshot_dir=snaps, memory_snapshot_dir=snaps,
                      memory_images={'s1': str(raw)},
                      chains={str(head): [str(head), str(base)]})

        getattr(t, path)()

        assert not (base.exists() or head.exists() or raw.exists())
        assert list(snaps.iterdir()) == []
        assert t.warnings == ''

    @unless_root
    def test_one_that_cannot_be_searched_keeps_what_is_recorded_there(
            self, tmp_path):
        """It is never listed, so one that cannot be is no reason to stop;
        but what it holds cannot be inspected, so it stays."""
        workdir, ov = self._dirs(tmp_path)
        boot = _qcow2(workdir / f'{VM}.qcow2')
        s2 = _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[boot], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]})
        ov.chmod(0)
        try:
            t.deprovision()
        finally:
            ov.chmod(0o700)

        t.session.destroy_vm.assert_called()
        assert not boot.exists() and s2.exists()
        assert f'left {s2} in place' in t.warnings

    @unless_root
    def test_one_that_cannot_be_looked_up_keeps_what_may_be_in_it(self,
                                                                  tmp_path):
        """As a retry decides, from the inventory saved before the undefine:
        a disk_snapshot_dir that cannot be looked up may be where the
        overlay is, under another name, so it is not taken for outside."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        head = _file(ov / f'{VM}.s1')
        locked = tmp_path / 'locked'
        (locked / 'ov').mkdir(parents=True)
        files = [str(head), str(base)]
        inventory = _inventory(
            disk_sources=[str(head)], chains={str(head): files},
            boot_family=files, identities=fs_safety.file_identities(files),
            overlays={})
        locked.chmod(0)
        try:
            outcome = disk_cleanup.remove_vm_storage(
                inventory, [str(workdir)], disk_cleanup.FilesInUse,
                overlay_dirs=[str(locked / 'ov')])
        finally:
            locked.chmod(0o700)

        assert head.exists() and base.exists()
        reasons = dict(outcome.kept)
        assert (f"cannot be told: {locked / 'ov'} could not be looked up"
                in reasons[str(head)])

    def test_a_retry_that_cannot_read_a_layer_forgets_nothing_below_it(
            self, tmp_path):
        """``h`` -> ``m`` -> ``s1`` -> base, ``m`` where nothing is removed
        from; ``h`` rebased onto nothing since, and ``m``'s chain unreadable
        at one retry: no retry after it removes ``s1`` or the base."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m = _file(tmp_path / 'unmanaged' / 'm.qcow2')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m: [m, s1, base], h: [h, m, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m, h))

        live = _live({s1: [s1, base], m: [m, s1, base], h: [h]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(m) in map(str, sources)
            else live(sources))
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m))

        t.session.backing_chains.side_effect = live
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m))

    def test_a_retry_keeps_what_a_layer_replaced_since_is_built_on(
            self, tmp_path):
        """``h`` -> ``m1`` -> ``m2`` -> ``s1`` -> base and ``x``, all of
        them the vm's and kept by the first attempt; since, ``h`` and
        ``m1`` rebased onto nothing and ``m2`` replaced by an image built on
        ``x``: ``x`` stays under it."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        names = ('h', 'm1', 'm2', 'x')
        h, m1, m2, x = (_file(ov / f'{VM}.{name}') for name in names)
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={name: [str(ov / f'{VM}.{name}')]
                                for name in names})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2, s1, base], m1: [m1, m2, s1, base],
            h: [h, m1, m2, s1, base]})
        t.session.snapshot_files_in_use.return_value = None
        t.deprovision()
        assert all(p.exists() for p in (base, s1, h, m1, m2, x))
        m2.rename(tmp_path / 'old-m2')
        _file(m2, b'replacement')

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m2: [m2, x], m1: [m1], h: [h]})
        t.session.snapshot_files_in_use.return_value = (
            disk_cleanup.FilesInUse())
        t.session.vm_storage_devices.return_value = None
        t.deprovision()

        assert m2.read_bytes() == b'replacement' and x.exists()

    def test_a_retry_keeps_what_any_one_of_them_is_rebased_onto(
            self, tmp_path):
        """Two only snapshots record, where nothing is removed from, the
        second named after the first and ``, as saved``; the second rebased
        onto ``s1`` since: ``s1`` and the base stay under it."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        h = _file(tmp_path / 'unmanaged' / 'h')
        twin = _file(tmp_path / 'unmanaged' / 'h, as saved')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'a': [str(h)], 'b': [str(twin)]},
                      in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({s1: [s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, h, twin))

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], twin: [twin, s1, base]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()

        assert s1.exists() and base.exists()

    def test_a_retry_with_no_chain_saved_for_one_keeps_everything(
            self, tmp_path):
        """One its snapshots recorded, with no chain saved for it: what it
        was built on was not decided with, and cannot be told now."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1, s2 = _file(ov / f'{VM}.s1'), _file(ov / f'{VM}.s2')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'s2': [str(s2)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], s2: [s2, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, s2))
        saved = json.loads(_saved(ov).read_text())
        assert saved['overlay_chains'] == {
            str(s2): [str(s2), str(s1), str(base)]}
        del saved['overlay_chains']
        _saved(ov).write_text(json.dumps(saved))
        s2.unlink()

        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert s1.exists() and base.exists()
        assert f'no chain was saved for {s2}' in t.warnings

    @pytest.mark.parametrize("at_first", ["gone", "standalone"])
    def test_a_retry_that_found_one_changed_keeps_everything_once_it_is_gone(
            self, tmp_path, at_first):
        """``h``, gone or standalone at first, found since on ``m`` ->
        ``s1`` -> base, ``m`` where nothing is removed from: what that retry
        found holds for every retry after it, ``h`` gone again or not."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m = _file(tmp_path / 'unmanaged' / 'm.qcow2')
        h = ov / f'{VM}.h'
        if at_first == "standalone":
            _file(h)
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m: [m, s1, base]})
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m))
        _file(h, b'on m')

        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m: [m, s1, base], h: [h, m, s1, base]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m, h))
        h.unlink()
        t.mgr.logger.reset_mock()
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m))
        assert f'{h}, ' in t.warnings
        assert 'when its teardown began' in t.warnings

    def test_a_retry_decides_with_the_chains_first_read_after_capture(
            self, tmp_path):
        """Unreadable at capture, ``h`` -> ``m`` -> ``s1`` -> base read by
        a retry, ``m`` where nothing is removed from; ``h`` replaced since
        by a standalone image: ``s1`` and the base stay under ``m``."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m = _file(tmp_path / 'unmanaged' / 'm.qcow2')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]})
        live = _live({s1: [s1, base], m: [m, s1, base], h: [h, m, s1, base]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(h) in map(str, sources)
            else live(sources))
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m, h))

        t.session.backing_chains.side_effect = live
        t.session.vm_storage_devices.return_value = None
        t.deprovision()
        assert all(p.exists() for p in (base, s1, m, h))
        h.rename(tmp_path / 'old-h')
        _file(h, b'standalone')
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m: [m, s1, base]})
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m))

    def test_a_retry_after_capture_could_not_read_them_can_be_resumed(
            self, tmp_path):
        """Unreadable at capture, ``h`` -> ``s1`` -> base read by a retry
        interrupted once ``h`` went: the next one finishes."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]})
        live = _live({s1: [s1, base], h: [h, s1, base]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(h) in map(str, sources)
            else live(sources))
        t.deprovision()
        assert all(p.exists() for p in (base, s1, h))

        t.session.backing_chains.side_effect = live
        t.session.vm_storage_devices.return_value = None
        TestRetriedTeardown._interrupt_at(t, s1)
        assert not h.exists() and s1.exists()
        t.deprovision()

        assert not (s1.exists() or base.exists())

    def test_a_retry_that_cannot_read_one_still_saves_that_another_changed(
            self, tmp_path):
        """``g``'s chain unreadable this time, ``h`` found on ``m`` ->
        ``s1`` -> base since: that is saved all the same, and holds once
        ``h`` is gone."""
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        m = _file(tmp_path / 'unmanaged' / 'm.qcow2')
        g = _file(tmp_path / 'unmanaged' / 'g.qcow2')
        h = ov / f'{VM}.h'
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'g': [str(g)], 'h': [str(h)]},
                      in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], m: [m, s1, base]})
        t.deprovision()
        _file(h)

        live = _live({s1: [s1, base], m: [m, s1, base], h: [h, m, s1, base]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(g) in map(str, sources)
            else live(sources))
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}
        t.deprovision()
        h.unlink()
        t.session.backing_chains.side_effect = live
        t.deprovision()

        assert all(p.exists() for p in (base, s1, m, g))

    def test_a_retry_that_cannot_save_what_it_found_removes_nothing(
            self, tmp_path):
        workdir, ov = self._dirs(tmp_path)
        base = _qcow2(workdir / f'{VM}.qcow2')
        s1 = _file(ov / f'{VM}.s1')
        h = ov / f'{VM}.h'
        t = _Teardown(workdir, disks=[s1], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]}, in_use={str(base): OTHER})
        t.session.backing_chains.side_effect = _live({s1: [s1, base]})
        t.deprovision()
        _file(h)
        t.session.backing_chains.side_effect = _live({
            s1: [s1, base], h: [h, s1, base]})
        t.session.vm_storage_devices.return_value = None
        t.session.disk_paths_in_use.return_value = {}

        with patch('boxman.providers.libvirt.vm_teardown.save_teardown_inventory',
                   side_effect=OSError(28, 'No space left on device')), \
                pytest.raises(ProvisionError, match='could not save what '
                                                    'this retry found'):
            t.deprovision()

        assert all(p.exists() for p in (base, s1, h))

    @unless_root
    def test_a_retry_saves_what_it_found_beside_an_inventory_through_dotdot(
            self, tmp_path):
        """Found without its locator, through a workdir spelled
        ``locked/link/..``: the chains a retry reads first are staged
        beside the inventory, where ``link/..`` leads, not in ``locked``,
        which that spelling folds to as text and which cannot be written."""
        work = tmp_path / 'work'
        (work / 'child').mkdir(parents=True)
        locked = tmp_path / 'locked'
        locked.mkdir()
        os.symlink(work / 'child', locked / 'link')
        ov = tmp_path / 'ov'
        ov.mkdir()
        boot = _qcow2(work / f'{VM}.qcow2')
        h = _file(ov / f'{VM}.h')
        t = _Teardown(work, disks=[boot], records=[], disk_snapshot_dir=ov,
                      overlays={'h': [str(h)]})
        live = _live({h: [h, boot]})
        t.session.backing_chains.side_effect = (
            lambda sources: None if str(h) in map(str, sources)
            else live(sources))
        t.deprovision()
        assert boot.exists() and h.exists()
        locator = config_cache.teardown_locator_dir()
        for name in os.listdir(locator):
            os.unlink(os.path.join(locator, name))
        spelled = os.path.join(locked, 'link', os.pardir)
        t.workdir = spelled
        t.mgr.config['clusters']['cluster_1']['workdir'] = spelled
        t.session.backing_chains.side_effect = live
        t.session.vm_storage_devices.return_value = None
        locked.chmod(0o555)
        try:
            t.deprovision()
        finally:
            locked.chmod(0o755)

        assert not (boot.exists() or h.exists())


class TestTheTeardownIsTheSessions:
    """``_teardown_vm`` hands one VM's teardown to its session
    (``teardown_vm``, ``providers/libvirt/vm_teardown.py``), with the
    directories the project's config names as the manager's own calls that
    read them, each made where the teardown needs it."""

    def test_it_hands_the_vm_and_the_readers_to_its_session(self):
        mgr = make_bare_manager({'project': 'demo', 'clusters': {}})
        session = session_double()
        with patch('boxman.providers.libvirt.vm_teardown.VMTeardown') as body:
            mgr._teardown_vm(session, VM, ['/wd'], ['/wd/data.qcow2'])
        readers = (mgr._cluster_workdirs, mgr._cluster_disk_snapshot_dirs,
                   mgr._cluster_memory_snapshot_dirs, mgr._split_workdirs,
                   mgr.collect_workdirs)
        session.teardown_vm.assert_called_once_with(
            VM, ['/wd'], ['/wd/data.qcow2'], **dict(zip(
                ('cluster_workdirs', 'cluster_disk_snapshot_dirs',
                 'cluster_memory_snapshot_dirs', 'split_workdirs',
                 'collect_workdirs'), readers, strict=True)))
        body.assert_called_once_with(session.logger, *readers)
        body.return_value._teardown_vm.assert_called_once_with(
            session, VM, ['/wd'], ['/wd/data.qcow2'])

    def test_a_disk_snapshot_dir_it_cannot_use_stops_it_before_the_inventory(
            self, tmp_path):
        """Read as the storage is inventoried: the domain stays defined, and
        nothing is saved or removed."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      disk_snapshot_dir='overlays')

        with pytest.raises(ConfigError, match='disk_snapshot_dir'):
            t.deprovision()

        t.session.destroy_vm.assert_not_called()
        assert boot.exists() and not _saved(tmp_path).exists()

    def test_a_memory_snapshot_dir_it_cannot_use_is_met_once_the_domain_is_gone(
            self, tmp_path):
        """Read only as the storage is removed, as before the teardown was
        the session's: the domain is undefined by then, and its storage is
        kept with the inventory a retry decides with."""
        boot = _qcow2(tmp_path / f'{VM}.qcow2')
        t = _Teardown(tmp_path, disks=[boot], records=[],
                      memory_snapshot_dir='snaps')

        with pytest.raises(ConfigError, match='memory_snapshot_dir'):
            t.deprovision()

        t.session.destroy_vm.assert_called_once_with(VM)
        assert boot.exists() and _saved(tmp_path).exists()
