"""
One spelling of the workspace for everything boxman writes and records
(#294 finding 4).

``workspace.path: <ws>/link/../vms``, with ``<ws>/link`` a symlink to
``<other>/deep``, names two directories: ``<ws>/vms`` with ``..`` folded as
written, ``<other>/vms`` where the kernel resolves it. The cluster files,
the disks and the pools went to the first, the SSH key pair and
``ssh_config`` to the second; the teardown looked for the boot disk in the
second and kept both disks, the data disk as "outside every cluster
workdir", the boot disk without a word.

Regression: the workspace path and each explicit cluster workdir are
respelled once, as the config is loaded (``workspace_file_path`` with no
root, the rule of the files ``workspace:`` names), and every
writer and the teardown use that spelling.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from boxman.manager import BoxmanManager
from boxman.manager_parts import workspace as workspace_module
from boxman.providers.libvirt import disk_cleanup
from boxman.providers.libvirt.vm_teardown import VMTeardown
from boxman.scripts import app
from boxman.utils import fs_safety
from boxman.utils.env_loader import workspace_file_path
from conftest import _run_cli, make_bare_manager
from test_cluster_sessions import VM as PAIRS_VM
from test_cluster_sessions import Libvirt, _in_process
from test_snapshot_prune_cli import VM as DEMO_VM
from test_snapshot_prune_cli import _rows, _Session
from test_vm_teardown_storage import VM, _file, _inventory, _record, _Teardown
from test_workspace_user_files import CONF_VARS, Host, Project

pytestmark = [pytest.mark.unit, pytest.mark.regression]


def _split(tmp_path):
    """``<ws>/link -> <other>/deep``; returns the spelling as written, the
    directory it names with ``..`` folded as written, and the one the
    kernel resolves it to."""
    root = Path(os.path.realpath(tmp_path))
    (root / 'other' / 'deep').mkdir(parents=True)
    (root / 'ws').mkdir()
    (root / 'ws' / 'link').symlink_to(root / 'other' / 'deep',
                                      target_is_directory=True)
    written = f"{root}/ws/link/../vms"
    return written, root / 'ws' / 'vms', root / 'other' / 'vms'


def _config(workspace_path, **cluster):
    return {
        'project': 'demo',
        'workspace': {'path': workspace_path},
        'clusters': {'cluster_1': {
            'vms': {'web': {'disks': [
                {'name': 'disk01', 'target': 'vdb', 'size': 1024}]}},
            **cluster}},
    }


def _loaded(config):
    mgr = make_bare_manager(config)
    mgr._runtime_name = 'local'
    mgr.resolve_workspace_defaults()
    return mgr


def _made(directory):
    """*directory* as provision leaves it: with its runtime marker, the
    sign that an earlier boxman made the project there."""
    return _file(directory / '.boxman-runtime', b'local\n')


def _adopted(config):
    """Loaded, then the upgrade copy made, as the CLI makes it for a verb
    that uses the files it copies."""
    mgr = _loaded(config)
    mgr.adopt_files_left_by_split()
    return mgr


class TestTheSpelling:

    def test_dotdot_is_folded_as_written_not_through_the_link(self, tmp_path):
        written, lexical, kernel = _split(tmp_path)

        assert workspace_file_path(written, None) == str(lexical)
        # what the kernel would open is another directory
        assert os.path.realpath(written) == str(kernel)

    def test_tilde_is_expanded_and_a_relative_path_made_absolute(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('HOME', str(tmp_path / 'home'))
        monkeypatch.chdir(tmp_path)

        assert workspace_file_path('~/ws/./vms/', None) == str(
            tmp_path / 'home/ws/vms')
        assert workspace_file_path('rel/vms', None) == str(tmp_path / 'rel/vms')

    def test_a_plain_absolute_path_is_unchanged(self):
        assert workspace_file_path('/srv/boxman/ws', None) == '/srv/boxman/ws'


class TestDecidedOnceAtLoad:

    def test_the_workspace_and_derived_workdir_are_respelled(self, tmp_path):
        written, lexical, _kernel = _split(tmp_path)
        config = _config(written)

        mgr = _loaded(config)

        assert config['workspace']['path'] == str(lexical)
        assert config['clusters']['cluster_1']['workdir'] == str(
            lexical / 'cluster_1')
        assert mgr._cluster_workdirs() == [str(lexical / 'cluster_1')]
        # the spellings as written are kept, for what an earlier boxman
        # left where the kernel resolves them
        assert mgr._workdirs_as_written == {
            str(lexical): [written],
            str(lexical / 'cluster_1'): [f"{written}/cluster_1"]}

    def test_an_explicit_cluster_workdir_is_respelled(self, tmp_path):
        written, lexical, _kernel = _split(tmp_path)
        config = _config(str(tmp_path / 'unused'), workdir=f"{written}/c1")

        mgr = _loaded(config)

        assert config['clusters']['cluster_1']['workdir'] == str(
            lexical / 'c1')
        assert mgr._workdirs_as_written[str(lexical / 'c1')] == [
            f"{written}/c1"]

    def test_a_path_already_in_its_spelling_records_nothing(self, tmp_path):
        mgr = _loaded(_config(str(tmp_path / 'ws')))

        assert mgr._workdirs_as_written == {}

    def test_a_second_load_keeps_what_the_first_recorded(self, tmp_path):
        """Review finding 9: the config is settled by then, so a second
        call records nothing, and used to replace the map with that.
        Latent -- the constructor is the only caller -- so asked here."""
        written, lexical, _kernel = _split(tmp_path)
        _file(lexical.parent.parent / 'other' / 'vms' / 'ssh_config')
        mgr = _loaded(_config(written))
        first = (dict(mgr._workdirs_as_written), mgr._split_files(),
                 mgr._split_workdirs())

        mgr.resolve_workspace_defaults()

        assert (mgr._workdirs_as_written, mgr._split_files(),
                mgr._split_workdirs()) == first
        assert first[1] and first[2]

    def test_two_spellings_of_one_directory_are_both_kept(self, tmp_path):
        """workspace.path and a cluster workdir that settle to one path:
        neither spelling as written hides the other's."""
        written, lexical, _kernel = _split(tmp_path)
        root = lexical.parent.parent
        mgr = _loaded(_config(written, workdir=f"{root}/ws/./vms"))

        assert mgr._workdirs_as_written[str(lexical)] == [
            written, f"{root}/ws/./vms"]


class TestEveryWriterUsesIt:

    def test_workspace_and_cluster_files(self, tmp_path):
        written, lexical, kernel = _split(tmp_path)
        mgr = _loaded(_config(written))

        mgr.provision_files()

        for name in ('env.sh', 'ansible.cfg', 'inventory/01-hosts.yml',
                     'cluster_1/inventory/01-hosts.yml'):
            assert (lexical / name).is_file(), name
        assert not kernel.exists()
        assert f"{lexical}/.ansible_facts" in (
            lexical / 'ansible.cfg').read_text()

    def test_the_ssh_key_pair(self, tmp_path, fake_shell):
        written, lexical, kernel = _split(tmp_path)
        mgr = _loaded(_config(written))

        def keygen(call):
            path = call.argv[call.argv.index('-f') + 1]
            Path(path).write_text('private')
            Path(f"{path}.pub").write_text('public')

        fake_shell.on('ssh-keygen', does=keygen)

        assert mgr.generate_ssh_keys()

        (call,) = fake_shell.calls
        assert call.argv[call.argv.index('-f') + 1] == str(
            lexical / 'id_ed25519_boxman')
        assert (lexical / 'id_ed25519_boxman.pub').is_file()
        assert not kernel.exists()

    def test_ssh_config(self, tmp_path):
        written, lexical, _kernel = _split(tmp_path)
        mgr = _loaded(_config(written))

        assert list(mgr._ssh_config_groups()) == [str(lexical / 'ssh_config')]


class TestTheTeardown:
    """The real per-VM teardown, with the VM's disks where libvirt has them
    -- spelled with ``..`` folded, as ``libvirt_disk_source`` and
    virt-install spell them."""

    @staticmethod
    def _teardown(tmp_path, monkeypatch, workdir_as_loaded, records):
        written, lexical, _kernel = _split(tmp_path)
        boot = _file(lexical / 'cluster_1' / f'{VM}.qcow2')
        data = _file(lexical / 'cluster_1' / f'{VM}_disk01.qcow2')
        t = _Teardown(lexical / 'cluster_1', disks=[boot, data],
                      records=records(data))
        config = _config(written)
        if workdir_as_loaded:
            t.mgr.config = config
            t.mgr.resolve_workspace_defaults()
        else:
            # as before the fix: the workdir as written
            config['clusters']['cluster_1']['workdir'] = f"{written}/cluster_1"
            t.mgr.config = config
        saved = []
        save = VMTeardown._save_teardown_inventory

        def keep_a_copy(teardown, inventory, save_dir):
            save(teardown, inventory, save_dir)
            with open(inventory.saved_at) as fobj:
                saved.append(json.load(fobj))

        monkeypatch.setattr(VMTeardown, '_save_teardown_inventory',
                            keep_a_copy)
        return t, config, boot, data, lexical, saved

    def _deprovision(self, t, config):
        cluster = config['clusters']['cluster_1']
        t.mgr._destroy_vm_and_disks('cluster_1', cluster, 'web',
                                    cluster['vms']['web'])

    @pytest.mark.parametrize('records', [
        pytest.param(lambda data: [_record('disk01', data)], id='recorded'),
        pytest.param(lambda data: None, id='legacy-by-name'),
    ])
    def test_both_disks_are_removed(self, tmp_path, monkeypatch, records):
        t, config, boot, data, lexical, saved = self._teardown(
            tmp_path, monkeypatch, True, records)

        self._deprovision(t, config)

        assert not boot.exists() and not data.exists()
        assert t.warnings == ''
        # the saved inventory spells every path one way
        (inventory,) = saved
        paths = [*inventory['disk_sources'], *inventory['boot_family'],
                 *(inventory['legacy_disks'] or []),
                 *(r['source'] for r in inventory['records'] or [])]
        assert paths and all(
            p.startswith(f"{lexical}/cluster_1/") for p in paths), paths
        if inventory['legacy_disks'] is not None:
            assert inventory['legacy_disks'] == [str(data)]

    def test_before_the_fix_both_were_kept_now_each_is_named(
            self, tmp_path, monkeypatch):
        """The workdir as written (``_destroy_removed_vm`` of a config
        respelled since would see the same): both disks stay, and each is
        named -- the boot disk was kept without a word."""
        t, config, boot, data, _lexical, _saved = self._teardown(
            tmp_path, monkeypatch, False, lambda data: [_record('disk01', data)])

        self._deprovision(t, config)

        assert boot.exists() and data.exists()
        assert f"left {boot} in place because {disk_cleanup._OUTSIDE}" in (
            t.warnings)
        assert f"left {data} in place because {disk_cleanup._OUTSIDE}" in (
            t.warnings)


class TestABootDiskNoRuleDecided:

    def test_one_in_a_workdir_not_listed_is_named(self, tmp_path):
        workdir = tmp_path / 'wd'
        boot = _file(workdir / f'{VM}.qcow2')
        inventory = _inventory(
            disk_sources=[str(boot)],
            identities=fs_safety.file_identities([str(boot)]))

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(workdir)], lambda: {})

        assert outcome.removed == []
        assert outcome.kept == [(str(boot), disk_cleanup._NOT_LISTED)]
        assert boot.exists()

    def test_one_outside_every_workdir_is_named_so(self, tmp_path):
        boot = _file(tmp_path / 'elsewhere' / f'{VM}.qcow2')
        inventory = _inventory(
            disk_sources=[str(boot)],
            identities=fs_safety.file_identities([str(boot)]))

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(tmp_path / 'wd')], lambda: {})

        assert outcome.kept == [(str(boot), disk_cleanup._OUTSIDE)]

    def test_one_listed_is_removed_as_before(self, tmp_path):
        workdir = tmp_path / 'wd'
        boot = _file(workdir / f'{VM}.qcow2')
        inventory = _inventory(
            disk_sources=[str(boot)], boot_family=[str(boot)],
            identities=fs_safety.file_identities([str(boot)]))

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(workdir)], lambda: {})

        assert outcome.removed == [str(boot)] and outcome.kept == []

    def test_a_legacy_disk_under_its_names_is_still_removed(self, tmp_path):
        """A config-declared disk whose name folds to ``<vm>.<x>``
        (``x/../<vm>.data``) is admitted by the legacy route (3); the
        fallback runs after it and leaves it to that route."""
        workdir = tmp_path / 'wd'
        disk = _file(workdir / f'{VM}.data.qcow2')
        inventory = _inventory(
            disk_sources=[str(disk)], boot_family=[str(disk)],
            legacy_disks=[str(disk)],
            identities=fs_safety.file_identities([str(disk)]))

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(workdir)], lambda: {})

        assert outcome.removed == [str(disk)] and outcome.kept == []

    def test_another_vms_disk_is_not_its_to_name(self, tmp_path):
        """Only a disk under its own names: an adopted or attached one is
        decided by the extra-disk rules."""
        workdir = tmp_path / 'wd'
        other = _file(workdir / 'someone-else.qcow2')
        inventory = _inventory(
            disk_sources=[str(other)],
            records_state=disk_cleanup.RECORDS_PRESENT, records=[],
            identities=fs_safety.file_identities([str(other)]))

        outcome = disk_cleanup.remove_vm_storage(
            inventory, [str(workdir)], lambda: {})

        assert [path for path, _ in outcome.kept] == [str(other)]
        assert outcome.kept[0][1] != disk_cleanup._NOT_LISTED


class TestAWorkspaceSplitByAnEarlierBoxman:
    """A workspace made before the fix has its key pair and ssh_config (a
    compose cluster: its docker-compose.yml and snapshots.json) where the
    kernel resolves the spelling as written. A verb that uses them copies
    each missing one into the directory boxman now uses, if that exists; the
    originals stay, and are named at teardown, not removed: that directory
    is outside the workspace, and may be another project's."""

    SSH = ('id_ed25519_boxman', 'id_ed25519_boxman.pub', 'ssh_config')

    def _made_before_the_fix(self, tmp_path, new_dir=True):
        written, lexical, kernel = _split(tmp_path)
        old = [_file(kernel / name, f'old {name}'.encode()) for name in
               self.SSH]
        os.chmod(old[0], 0o600)
        if new_dir:
            _file(lexical / 'cluster_1' / f'{VM}.qcow2')  # its disks
            _made(lexical)
        return written, lexical, kernel, old

    @staticmethod
    def _warnings(mgr):
        return [str(c.args[0]) for c in mgr.logger.warning.call_args_list]

    def test_the_key_pair_and_ssh_config_are_copied(self, tmp_path):
        written, lexical, kernel, old = self._made_before_the_fix(tmp_path)

        mgr = _adopted(_config(written))

        for path in old:
            new = lexical / path.name
            assert new.read_bytes() == path.read_bytes()
            assert path.exists()
            assert (os.stat(new).st_mode & 0o777) == (
                os.stat(path).st_mode & 0o777)
        assert (os.stat(lexical / 'id_ed25519_boxman').st_mode & 0o777) == 0o600
        warnings = self._warnings(mgr)
        assert len(warnings) == 3
        assert all(w.startswith(f"copied {written}/") for w in warnings)

    def test_the_copied_key_pair_is_the_one_used(self, tmp_path, fake_shell):
        """``up`` on running VMs only rewrites ssh_config: the IdentityFile
        it names is the key the VMs trust, not a missing one."""
        written, lexical, _kernel, old = self._made_before_the_fix(tmp_path)
        mgr = _adopted(_config(written))

        # no answer for ssh-keygen: a run of it fails the test
        assert mgr.generate_ssh_keys()

        assert fake_shell.calls == []
        assert (lexical / 'id_ed25519_boxman').read_bytes() == old[0].read_bytes()

    def test_a_file_already_there_is_never_overwritten(self, tmp_path):
        written, lexical, _kernel, _old = self._made_before_the_fix(tmp_path)
        _file(lexical / 'id_ed25519_boxman', b'mine')

        mgr = _adopted(_config(written))

        assert (lexical / 'id_ed25519_boxman').read_bytes() == b'mine'
        assert not any('id_ed25519_boxman ' in w or
                       w.startswith(f"copied {written}/id_ed25519_boxman to")
                       for w in self._warnings(mgr))

    def test_nothing_is_copied_into_a_project_not_made_yet(self, tmp_path):
        written, lexical, _kernel, _old = self._made_before_the_fix(
            tmp_path, new_dir=False)

        mgr = _adopted(_config(written))

        assert not lexical.exists()
        assert self._warnings(mgr) == []

    def test_a_compose_clusters_files_are_copied(self, tmp_path):
        written, lexical, kernel = _split(tmp_path)
        old = [_file(kernel / 'dc1' / name, f'old {name}'.encode())
               for name in ('docker-compose.yml', 'snapshots.json')]
        _made(lexical / 'dc1')
        config = {'project': 'demo', 'workspace': {'path': written},
                  'clusters': {'dc1': {'provider': 'docker-compose',
                                       'boxes': {'web': {'image': 'nginx'}}}}}

        _adopted(config)

        assert config['clusters']['dc1']['workdir'] == str(lexical / 'dc1')
        for path in old:
            # where the compose session's teardown looks for it
            assert (lexical / 'dc1' / path.name).read_bytes() == (
                path.read_bytes())

    def test_teardown_names_the_originals_once_and_keeps_them(self, tmp_path):
        written, lexical, kernel, old = self._made_before_the_fix(tmp_path)
        mgr = _adopted(_config(written))
        mgr.logger.reset_mock()

        mgr.deprovision_files()

        assert not any((lexical / name).exists() for name in self.SSH)
        assert all(path.exists() for path in old)
        warnings = self._warnings(mgr)
        assert len(warnings) == 3
        for path, warning in zip(old, warnings, strict=True):
            assert warning.startswith(
                f"left {written}/{path.name} ({kernel / path.name}) in place")
            assert str(lexical) in warning

    def test_two_spellings_of_one_directory_still_name_them(self, tmp_path):
        written, lexical, _kernel, old = self._made_before_the_fix(tmp_path)
        root = lexical.parent.parent
        mgr = _loaded(_config(written, workdir=f"{root}/ws/./vms"))
        mgr.logger.reset_mock()

        mgr.deprovision_files()

        assert len(self._warnings(mgr)) == 3

    def test_nothing_is_named_when_there_is_no_split(self, tmp_path):
        ws = tmp_path / 'ws'
        _file(ws / 'id_ed25519_boxman')
        mgr = _loaded(_config(f"{ws}/./"))

        mgr.deprovision_files()

        assert mgr.logger.warning.call_args_list == []
        assert not (ws / 'id_ed25519_boxman').exists()


class TestTheUpgradeCopyIsCareful:
    """Second review of the upgrade copy (#294 finding 4)."""

    def test_a_symlinked_key_is_copied_through_the_link(self, tmp_path):
        """generate_ssh_keys() used a symlinked key as it was; a new key
        made in its place would lock the running VMs out."""
        written, lexical, kernel = _split(tmp_path)
        real_key = _file(tmp_path / 'keys' / 'real', b'the trusted key')
        os.chmod(real_key, 0o600)
        kernel.mkdir(parents=True)
        (kernel / 'id_ed25519_boxman').symlink_to(real_key)
        _made(lexical)

        _adopted(_config(written))

        copy = lexical / 'id_ed25519_boxman'
        assert not copy.is_symlink()
        assert copy.read_bytes() == b'the trusted key'
        assert (os.stat(copy).st_mode & 0o777) == 0o600

    def test_a_compose_cluster_dir_not_there_yet_is_made(self, tmp_path):
        """A compose cluster all of whose services come from compose_extra
        left nothing in its new workdir; the workspace says it was made."""
        written, lexical, kernel = _split(tmp_path)
        manifest = _file(kernel / 'dc1' / 'docker-compose.yml', b'services: {}')
        _made(lexical)
        config = {'project': 'demo', 'workspace': {'path': written},
                  'clusters': {'dc1': {'provider': 'docker-compose',
                                       'boxes': {'web': {'image': 'nginx'}}}}}

        _adopted(config)

        assert (lexical / 'dc1' / 'docker-compose.yml').read_bytes() == (
            manifest.read_bytes())

    def test_a_failed_copy_leaves_nothing_under_the_name(self, tmp_path,
                                                         monkeypatch):
        written, lexical, kernel = _split(tmp_path)
        _file(kernel / 'id_ed25519_boxman', b'the trusted key')
        _made(lexical)

        def full(_fd):
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(os, 'fsync', full)
        mgr = _adopted(_config(written))

        assert sorted(p.name for p in lexical.iterdir()) == ['.boxman-runtime']
        assert any(str(c.args[0]).startswith('could not copy')
                   for c in mgr.logger.warning.call_args_list)

        monkeypatch.undo()
        _adopted(_config(written))

        assert (lexical / 'id_ed25519_boxman').read_bytes() == (
            b'the trusted key')
        assert not list(lexical.glob('.boxman-copy.*'))

    def test_a_staging_file_already_there_is_left_alone(self, tmp_path):
        """A name a killed copy left (or another process uses) is neither
        reused nor removed: the copy stages under a name of its own."""
        written, lexical, kernel = _split(tmp_path)
        _file(kernel / 'id_ed25519_boxman', b'the trusted key')
        _made(lexical)
        other = _file(lexical / f'.boxman-copy.{os.getpid()}.id_ed25519_boxman',
                      b'not ours')

        _adopted(_config(written))

        assert other.read_bytes() == b'not ours'
        assert (lexical / 'id_ed25519_boxman').read_bytes() == (
            b'the trusted key')
        assert [p.name for p in lexical.glob('.boxman-copy.*')] == [other.name]


class TestMemoryImagesOfASplitWorkspace:
    """A boxman before the fix wrote snapshot memory images to the workdir
    as written, where the kernel resolves it. The teardown looks there as in
    a memory_snapshot_dir: the ones its snapshots recorded go, any other
    named as its memory image is named."""

    def test_recorded_ones_are_removed_and_others_named(self, tmp_path):
        written, lexical, kernel = _split(tmp_path)
        boot = _file(lexical / 'cluster_1' / f'{VM}.qcow2')
        recorded = _file(kernel / 'cluster_1' / f'{VM}_snapshot_s1.raw')
        unrecorded = _file(kernel / 'cluster_1' / f'{VM}_snapshot_s0.raw')
        t = _Teardown(lexical / 'cluster_1', disks=[boot], records=[],
                      memory_images={'s1': str(recorded)})
        config = _config(written)
        t.mgr.config = config
        t.mgr.resolve_workspace_defaults()

        cluster = config['clusters']['cluster_1']
        t.mgr._destroy_vm_and_disks('cluster_1', cluster, 'web',
                                    cluster['vms']['web'])

        assert not boot.exists() and not recorded.exists()
        assert unrecorded.exists()
        assert (f"left {written}/cluster_1/{unrecorded.name} in place "
                f"because none of its snapshots") in t.warnings
        assert str(recorded) not in t.warnings

    def test_a_fresh_project_has_no_such_directory(self, tmp_path):
        written, lexical, _kernel = _split(tmp_path)
        mgr = _loaded(_config(written))

        # named, but absent: a teardown finds nothing there and says nothing
        assert mgr._split_workdirs() == [f"{written}/cluster_1"]



# ---------------------------------------------------------------------------
# through main(): a project an earlier boxman split, and the verbs on it
# ---------------------------------------------------------------------------

SSH = ('id_ed25519_boxman', 'id_ed25519_boxman.pub', 'ssh_config')

COMPOSE = """\
version: '2.0'
project: ufc
workspace:
  path: {ws}
clusters:
  web:
    provider: docker-compose
    boxes:
      app:
        image: alpine:3
"""


@pytest.fixture
def split_project(tmp_path, monkeypatch, fake_shell):
    """test_workspace_user_files' one-VM project (``c1``, ``vm01``) as a
    boxman before #294's fix left it: ``workspace.path:
    <r>/ws/link/../vms``, the project made in ``<r>/ws/vms`` (its runtime
    markers there), its key pair and ``ssh_config`` in ``<r>/other/vms``,
    where the kernel resolves that spelling."""
    for name in CONF_VARS:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.chdir(tmp_path)
    written, lexical, kernel = _split(tmp_path)
    host = Host(tmp_path / "host.json", lexical / "id_ed25519_boxman")
    fake_shell.on(when=lambda call: True, does=host.answer)
    (tmp_path / "boxman.yml").write_text("runtime: local\n")
    project = Project(tmp_path, host, fake_shell)
    project.ws = Path(written)
    project.write()
    for name in SSH:
        _file(kernel / name, f"old {name}".encode())
    os.chmod(kernel / SSH[0], 0o600)
    for directory in (lexical, lexical / "c1"):
        _file(directory / ".boxman-runtime", b"local\n")
    project.lexical, project.kernel = lexical, kernel
    return project


def _logged(captured_logs, level=logging.WARNING) -> list[str]:
    return [r.getMessage() for r in captured_logs.records
            if r.levelno == level]


def _copied(captured_logs) -> list[str]:
    return [m for m in _logged(captured_logs) if m.startswith("copied ")]


class TestTheCopyIsMadeForAVerbThatUsesIt:
    """Review finding 1: the copy was made at load, for every verb. Only a
    verb that uses the files makes it now, once nothing has refused it:
    ``conf``, ``ps`` and a refused verb leave the workspace as it is."""

    @pytest.mark.parametrize("argv", [
        ("conf",), ("conf", "--json"), ("ps",), ("ps", "--json")],
        ids=["conf", "conf --json", "ps", "ps --json"])
    def test_a_verb_that_only_shows_copies_nothing(
            self, split_project, captured_logs, capsys, argv):
        assert split_project.cli(*argv) == 0

        if "--json" in argv:
            json.loads(capsys.readouterr().out)
        assert not any((split_project.lexical / name).exists()
                       for name in SSH)
        assert _copied(captured_logs) == []

    def test_a_verb_refused_copies_nothing(self, split_project,
                                           captured_logs):
        """A compose-only project: storage df ends at the capability
        check, nothing run."""
        project = split_project
        project.conf.write_text(COMPOSE.format(ws=project.ws))
        old = _file(project.kernel / "web" / "docker-compose.yml",
                    b"services: {}\n")

        assert project.cli("storage", "df") == 2

        assert _logged(captured_logs, logging.ERROR) == [
            "'storage df' needs storage, which no selected cluster has "
            "(web: docker-compose)"]
        assert not (project.lexical / "web").exists()
        assert old.exists() and _copied(captured_logs) == []

    @pytest.mark.parametrize("argv", [
        ("run", "--cmd", "true"), ("ssh", "c1_vm01")], ids=["run", "ssh"])
    def test_a_verb_that_uses_them_copies_them_once(
            self, split_project, captured_logs, argv):
        project = split_project

        assert project.cli(*argv) == 0

        for name in SSH:
            assert (project.lexical / name).read_bytes() == (
                project.kernel / name).read_bytes()
        assert [m.split(" (")[0] for m in _copied(captured_logs)] == [
            f"copied {project.ws}/{name}" for name in SSH]

        captured_logs.clear()
        assert project.cli(*argv) == 0
        assert _copied(captured_logs) == []


class TestOnlyAProjectMadeThereGetsTheCopy:
    """Review finding 5: a directory that is there is no sign the project
    was made there. A new project whose workspace exists, empty, while
    where the kernel resolves its spelling is another project's
    workspace, got that project's key pair, and then used it."""

    @pytest.fixture
    def new_project(self, split_project):
        project = split_project
        # nothing of this project's yet: no runtime marker, nothing made
        for path in sorted(project.lexical.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        return project

    def test_another_projects_files_are_not_copied(self, new_project,
                                                   captured_logs):
        project = new_project

        assert project.cli("run", "--cmd", "true") == 0

        assert sorted(os.listdir(project.lexical)) == []
        assert _copied(captured_logs) == []

    def test_provision_makes_a_key_pair_of_its_own(self, new_project,
                                                   captured_logs):
        project = new_project
        theirs = (project.kernel / "id_ed25519_boxman").read_bytes()

        project.cli("provision")

        keygen = project.shell.ran("ssh-keygen")
        assert keygen.argv[keygen.argv.index("-f") + 1] == str(
            project.lexical / "id_ed25519_boxman")
        assert (project.lexical / "id_ed25519_boxman").read_bytes() != theirs
        assert (project.kernel / "id_ed25519_boxman").read_bytes() == theirs
        assert _copied(captured_logs) == []

    def test_a_compose_cluster_not_made_yet_is_covered_by_the_workspace(
            self, split_project):
        """The workspace's marker: a compose cluster all of whose services
        come from compose_extra left its own directory empty."""
        project = split_project
        project.conf.write_text(COMPOSE.format(ws=project.ws))
        old = _file(project.kernel / "web" / "docker-compose.yml",
                    b"services: {}\n")

        assert project.cli("exec", "web.app", "--", "true") == 0

        assert (project.lexical / "web" / "docker-compose.yml").read_bytes() \
            == old.read_bytes()


def test_a_copy_another_boxman_published_meanwhile_is_no_failure(
        split_project, captured_logs, monkeypatch):
    """Review finding 7: two commands started together after the upgrade.
    The other one publishes the key between the check and the link: it is
    not replaced, and the user is not told that a copy failed."""
    project = split_project
    key = project.lexical / "id_ed25519_boxman"
    staging = workspace_module.mkstemp_in

    def raced(directory, **kwargs):
        if not key.exists():
            key.write_bytes(b"the other boxman's copy")
        return staging(directory, **kwargs)

    monkeypatch.setattr(workspace_module, "mkstemp_in", raced)

    assert project.cli("run", "--cmd", "true") == 0

    assert key.read_bytes() == b"the other boxman's copy"
    assert not list(project.lexical.glob(".boxman-copy.*"))
    assert not [m for m in _logged(captured_logs)
                if m.startswith("could not copy")]
    # the two it did copy
    assert [m.split(" (")[0] for m in _copied(captured_logs)] == [
        f"copied {project.ws}/{name}" for name in SSH[1:]]


def test_a_key_that_was_a_link_is_said_to_be_one(split_project, tmp_path,
                                                 captured_logs):
    """Review finding 6: a key that is a link to the user's own key is
    copied through the link (a new key would lock the VMs out), and the
    notice says that the copy is key material of its own now."""
    project = split_project
    real_key = _file(tmp_path / "keys" / "personal", b"the trusted key")
    old = project.kernel / "id_ed25519_boxman"
    old.unlink()
    old.symlink_to(real_key)

    assert project.cli("run", "--cmd", "true") == 0

    copy = project.lexical / "id_ed25519_boxman"
    assert not copy.is_symlink() and copy.read_bytes() == b"the trusted key"
    [notice] = [m for m in _copied(captured_logs)
                if m.startswith(f"copied {project.ws}/id_ed25519_boxman ")]
    assert notice.endswith(
        f"project is torn down. It was a link to {real_key}: the copy is a "
        f"file of its own, holding what that holds")
    assert all("It was a link" not in m for m in _copied(captured_logs)
               if m != notice)


def test_the_old_global_authorized_keys_is_named_at_teardown(
        split_project, captured_logs):
    """Review finding 8: an earlier boxman wrote it in the cluster's workdir
    as written. It holds public keys only, and the next ssh setup writes it
    again where boxman now looks, so it is not copied; the teardown names
    it with the key pair and ssh_config, so "the originals are named" is
    whole."""
    project = split_project
    old = _file(project.kernel / "c1" / "global_authorized_keys", b"ssh-ed25519 A")

    assert project.cli("deprovision", "--cleanup") == 0

    assert old.exists()
    assert not (project.lexical / "c1" / "global_authorized_keys").exists()
    left = [m for m in _logged(captured_logs) if m.startswith("left ")
            and "where the kernel resolves the workdir" in m]
    assert [m.split(" (")[0] for m in left] == [
        *(f"left {project.ws}/{name}" for name in SSH),
        f"left {project.ws}/c1/global_authorized_keys"]


PAIRS = """\
project: pairs
workspace:
  path: {ws}
provider:
  libvirt:
    use_sudo: false
clusters:
  c1:
    workdir: {workdir}
    base_image: some-template
    admin_user: admin
    admin_pass: secret
    networks:
      mgmt:
        network: 10.77.0.0/24
    vms:
      vm01:
        hostname: vm01
        network_adapters:
          - name: adapter_1
            network_source: mgmt
"""


class TestABootDiskKeptOutsideTheWorkdir:
    """Review finding 2: the cluster's workdir edited after its VM was
    made. deprovision keeps the boot disk as outside every cluster workdir
    (rule 2c, named), and saves its inventory beside it. Once the workdir
    is corrected, the retry -- the domain gone by then -- decided with the
    family the first attempt listed elsewhere: it kept the disk again, "not
    in the directory its boot disk was looked for in", on every retry."""

    def _deprovision(self, tmp_path, workdir) -> int:
        conf = tmp_path / "conf.yml"
        conf.write_text(PAIRS.format(ws=tmp_path / "ws", workdir=workdir))
        return _run_cli(["--conf", str(conf), "--boxman-conf",
                         str(tmp_path / "boxman.yml"), "deprovision"])

    def test_the_retry_removes_it_once_the_workdir_is_corrected(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        monkeypatch.setattr(BoxmanManager, "_run_parallel", _in_process)
        monkeypatch.setattr("boxman.manager_parts.vms.Queue", queue.Queue)
        monkeypatch.setattr(time, "sleep", lambda _seconds: None)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "boxman.yml").write_text("runtime: local\n")
        made_in = tmp_path / "elsewhere"
        host = Libvirt(str(made_in), {PAIRS_VM: "shut off"})
        fake_shell.on("virsh", does=host.virsh)
        fake_shell.on("qemu-img", "info", "--backing-chain",
                      does=lambda call: json.dumps([{
                          "filename": call.argv[-1], "format": "qcow2",
                          "virtual-size": 1, "actual-size": 1}]))
        boot = _file(Path(host.disk(PAIRS_VM)))
        saved = Path(disk_cleanup.teardown_inventory_path(str(made_in),
                                                          PAIRS_VM))

        assert self._deprovision(tmp_path, tmp_path / "ws" / "c1") == 0

        assert PAIRS_VM not in host.domains and boot.exists()
        assert (f"{PAIRS_VM}: left {boot} in place because "
                f"{disk_cleanup._OUTSIDE}") in _logged(captured_logs)
        assert saved.exists()

        captured_logs.clear()
        assert self._deprovision(tmp_path, made_in) == 0

        assert not boot.exists()
        assert not [m for m in _logged(captured_logs) if str(boot) in m]
        # with nothing kept, the inventory has done its job
        assert not saved.exists()


def test_snapshot_prune_scans_the_old_workdir_too(tmp_path, monkeypatch,
                                                  capsys):
    """Review finding 4: a memory image an earlier boxman wrote to the
    workdir as the kernel resolves it, whose snapshot is gone, is where
    snapshot delete sends the user to prune. prune scanned only the folded
    workdir, so no verb removed it. Through main(), with the prune tests'
    session double for libvirt."""
    written, lexical, kernel = _split(tmp_path)
    (lexical / "c1").mkdir(parents=True)
    orphan = _file(kernel / "c1" / f"{DEMO_VM}_snapshot_gone.raw", b"ram")
    conf = tmp_path / "conf.yml"
    conf.write_text(f"project: demo\nworkspace:\n  path: {written}\n"
                    f"clusters:\n  c1:\n    vms:\n      vm01: {{}}\n")
    (tmp_path / "boxman.yml").write_text("runtime: local\n")
    session = _Session()

    def sessions(manager, _boxman_config, _providers):
        manager._sessions = {"libvirt": session}
        manager._provider = session

    monkeypatch.setattr(app, "_build_sessions", sessions)

    assert _run_cli(["--conf", str(conf), "--boxman-conf",
                     str(tmp_path / "boxman.yml"), "snapshot", "prune",
                     "--dry-run", "--min-age", "0"]) == 0

    out = capsys.readouterr().out
    # under its spelling as written, which the kernel resolves to kernel/c1
    old_dir = f"{written}/c1"
    assert out.splitlines()[0].endswith(
        f"2 directories: {lexical / 'c1'}, {old_dir}"), out
    assert _rows(out)[f"{old_dir}/{orphan.name}"][0] == "removable", out

    assert _run_cli(["--conf", str(conf), "--boxman-conf",
                     str(tmp_path / "boxman.yml"), "snapshot", "prune",
                     "-y", "--min-age", "0"]) == 0
    assert not orphan.exists()


def test_a_dotdot_in_a_name_under_the_workspace_is_folded_as_written(
        tmp_path, monkeypatch, fake_shell):
    """The 12-12 review's split one level down: ``workspace.path:
    <r>/ws/vms``, a symlink to ``<r>/data/deep``, and a cluster whose
    ``admin_key_name: ../shared_key`` and ``ssh_config:
    ../shared_ssh_config``. The key pair was written by the name joined
    raw, which the kernel resolves to ``<r>/data``, and the teardown folded
    it to ``<r>/ws`` and found nothing: the pair stayed, unnamed.
    ``ssh_config`` goes through workspace_file_path() since #356; the key
    pair now does too, everywhere it is read."""
    for name in CONF_VARS:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.chdir(tmp_path)
    root = Path(os.path.realpath(tmp_path))
    (root / "data" / "deep").mkdir(parents=True)
    (root / "ws").mkdir()
    (root / "ws" / "vms").symlink_to(root / "data" / "deep",
                                     target_is_directory=True)
    host = Host(tmp_path / "host.json", root / "ws" / "shared_key")
    fake_shell.on(when=lambda call: True, does=host.answer)
    (tmp_path / "boxman.yml").write_text("runtime: local\n")
    project = Project(tmp_path, host, fake_shell)
    project.ws = root / "ws" / "vms"
    project.write()
    text = project.conf.read_text()
    project.conf.write_text(
        text.replace("admin_key_name: id_ed25519_boxman",
                     "admin_key_name: ../shared_key")
        .replace("ssh_config: ssh_config", "ssh_config: ../shared_ssh_config"))
    folded = [root / "ws" / name for name in
              ("shared_key", "shared_key.pub", "shared_ssh_config")]

    project.cli("provision")

    keygen = fake_shell.ran("ssh-keygen")
    assert keygen.argv[keygen.argv.index("-f") + 1] == str(folded[0])
    assert all(path.is_file() for path in folded)
    assert sorted(os.listdir(root / "data")) == ["deep"]

    assert project.cli("deprovision", "--cleanup") == 0

    assert not any(path.exists() for path in folded)
    assert sorted(os.listdir(root / "data")) == ["deep"]


# ---------------------------------------------------------------------------
# review finding 10: the rules no test pinned (the review's five tests, with
# the copy made as the CLI makes it, and the marker as the sign)
# ---------------------------------------------------------------------------

def _mgr_warnings(mgr):
    return [str(c.args[0]) for c in mgr.logger.warning.call_args_list]


class TestRulesNoTestPinned:

    def test_a_symlinked_path_with_no_dotdot_keeps_its_spelling(
            self, tmp_path):
        """/home -> /data/home: nothing to fold, so nothing is respelled."""
        root = Path(os.path.realpath(tmp_path))
        (root / 'data' / 'home' / 'u').mkdir(parents=True)
        (root / 'home').symlink_to(root / 'data' / 'home')
        config = _config(f"{root}/home/u/ws")

        mgr = _loaded(config)

        assert config['workspace']['path'] == f"{root}/home/u/ws"
        assert (config['clusters']['cluster_1']['workdir']
                == f"{root}/home/u/ws/cluster_1")
        assert mgr._split_files() == [] and mgr._split_workdirs() == []

    def test_a_file_published_meanwhile_is_not_replaced(self, tmp_path,
                                                        monkeypatch):
        """Another boxman publishes the key between the check and the
        link: link() never replaces it (os.replace would)."""
        written, lexical, kernel = _split(tmp_path)
        _file(kernel / 'id_ed25519_boxman', b'old')
        _made(lexical)
        staging = workspace_module.mkstemp_in

        def raced(directory, **kwargs):
            (lexical / 'id_ed25519_boxman').write_bytes(b'the other boxman')
            return staging(directory, **kwargs)

        monkeypatch.setattr(workspace_module, 'mkstemp_in', raced)

        _adopted(_config(written))

        assert (lexical / 'id_ed25519_boxman').read_bytes() == (
            b'the other boxman')
        assert not list(lexical.glob('.boxman-copy.*'))

    def test_a_source_that_is_no_regular_file_is_left_alone(self, tmp_path):
        """A directory here; a FIFO under that name would block the open."""
        written, lexical, kernel = _split(tmp_path)
        (kernel / 'ssh_config').mkdir(parents=True)
        _made(lexical)

        mgr = _adopted(_config(written))

        assert not (lexical / 'ssh_config').exists()
        assert _mgr_warnings(mgr) == []

    def test_nothing_is_named_when_there_is_no_split(self, tmp_path,
                                                     monkeypatch):
        """As destroy calls it: the scan spares the workspace's own files,
        so they are still there when what is left is named."""
        monkeypatch.setenv('HOME', str(tmp_path))
        for name in SSH:
            _file(tmp_path / 'ws' / name)
        mgr = _loaded(_config('~/ws'))
        mgr.logger.reset_mock()
        tree = MagicMock()
        tree.holds.return_value = True

        mgr.deprovision_files((MagicMock(), tree))

        assert mgr._split_files() == []
        assert _mgr_warnings(mgr) == []

    def test_only_memory_images_go_from_the_old_directory(self, tmp_path):
        """The old directory is where memory images are looked for, not a
        cluster workdir: nothing else under the vm's names goes from it."""
        written, lexical, kernel = _split(tmp_path)
        boot = _file(lexical / 'cluster_1' / f'{VM}.qcow2')
        data = _file(kernel / 'cluster_1' / f'{VM}_disk01.qcow2')
        stray = _file(kernel / 'cluster_1' / f'{VM}.s1')
        t = _Teardown(lexical / 'cluster_1', disks=[boot, data],
                      records=[_record('disk01', data)])
        config = _config(written)
        t.mgr.config = config
        t.mgr.resolve_workspace_defaults()
        cluster = config['clusters']['cluster_1']

        t.mgr._destroy_vm_and_disks('cluster_1', cluster, 'web',
                                    cluster['vms']['web'])

        assert not boot.exists()
        assert data.exists() and stray.exists()
