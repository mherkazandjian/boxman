"""
Unit tests for boxman.providers.libvirt.disk_cleanup: where a teardown's
own files are staged, the inventory its locator names, and
``remove_if_unchanged``. What a teardown removes is in
``test_vm_teardown_storage.py``.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from boxman.providers.libvirt.disk_cleanup import (
    StorageInventory,
    load_teardown_inventory,
    read_teardown_locator,
    save_teardown_inventory,
    save_teardown_locator,
)
from boxman.utils.fs_safety import file_identities, remove_if_unchanged

pytestmark = pytest.mark.unit


class TestTeardownFilesAreStagedBesideThem:
    """The teardown inventory and its locator are each written into a
    staging file beside them and renamed over them. Since Python 3.12
    ``tempfile.mkstemp`` folds ``link/..`` out of its directory before it
    creates the file, so the staging file was made in another directory,
    or, as here, in none, and the teardown stopped there (#260)."""

    @staticmethod
    def _beside_target(tmp_path: Path, name: str) -> tuple[Path, str]:
        """*name* beside the link's target, and ``link/../<name>``, its
        spelling through the link; folded as text, that is a *name* beside
        the link, which does not exist."""
        actual = tmp_path / "actual"
        (actual / "deep").mkdir(parents=True)
        (tmp_path / "link").symlink_to(actual / "deep",
                                       target_is_directory=True)
        return actual / name, str(tmp_path / "link" / ".." / name)

    def test_an_inventory_beside_disks_spelled_through_a_symlink_and_dotdot(
            self, tmp_path: Path):
        disks, directory = self._beside_target(tmp_path, "vms")
        disks.mkdir()
        inventory = StorageInventory(
            vm_name="vm01", disk_sources=[], media_sources=[], records=[],
            records_state="present", chains={}, boot_family=[],
            legacy_disks=None)

        path = save_teardown_inventory(inventory, directory)

        assert load_teardown_inventory(path, "vm01").vm_name == "vm01"
        assert [p.name for p in disks.iterdir()] == [
            ".boxman-teardown-vm01.json"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["actual", "link"]

    def test_a_locator_spelled_through_a_symlink_and_dotdot(
            self, tmp_path: Path):
        locators, directory = self._beside_target(tmp_path, "teardown")
        locator = os.path.join(directory, "vm01.json")
        inventory = str(tmp_path / ".boxman-teardown-vm01.json")

        save_teardown_locator(locator, "vm01", inventory)

        assert read_teardown_locator(locator, "vm01") == inventory
        assert [p.name for p in locators.iterdir()] == ["vm01.json"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["actual", "link"]


class TestTeardownLocatorNamesTheSavedInventory:
    """A retry reads the inventory the locator names. The locator recorded
    ``os.path.abspath`` of where it was saved, which folds ``link/..`` as
    text: for an inventory saved through ``link/..`` it named a file in
    another directory, missing there (the retry stopped) or a stale one
    (the retry decided with it)."""

    @staticmethod
    def _inventory(disk_source: str) -> StorageInventory:
        return StorageInventory(
            vm_name="vm01", disk_sources=[disk_source], media_sources=[],
            records=[], records_state="present", chains={}, boot_family=[],
            legacy_disks=None)

    @pytest.mark.parametrize("stale", [False, True],
                             ids=["none-folded", "stale-folded"])
    @pytest.mark.parametrize("relative", [False, True],
                             ids=["absolute", "relative"])
    def test_an_inventory_saved_through_a_symlink_and_dotdot(
            self, tmp_path: Path, monkeypatch, relative, stale):
        disks, directory = TestTeardownFilesAreStagedBesideThem._beside_target(
            tmp_path, "vms")
        disks.mkdir()
        if stale:
            # where link/../vms folds to as text: an earlier inventory there
            (tmp_path / "vms").mkdir()
            save_teardown_inventory(self._inventory("/stale.qcow2"),
                                    str(tmp_path / "vms"))
        if relative:
            monkeypatch.chdir(tmp_path)
            directory = os.path.join("link", "..", "vms")
        saved = save_teardown_inventory(self._inventory("/current.qcow2"),
                                        directory)
        locator = str(tmp_path / "locators" / "vm01.json")

        save_teardown_locator(locator, "vm01", saved)

        located = read_teardown_locator(locator, "vm01")
        assert os.path.isfile(located), located
        assert os.path.samefile(located, disks / ".boxman-teardown-vm01.json")
        assert load_teardown_inventory(located, "vm01").disk_sources == [
            "/current.qcow2"]


class TestRemoveIfUnchanged:
    """The claim rename can fail; its still-empty private directory must
    not be left behind in the workdir (#212 review round 3, R3-1)."""

    @pytest.mark.parametrize("err", [errno.EACCES, errno.EXDEV])
    def test_a_failed_claim_keeps_the_file_and_leaves_no_debris(
            self, tmp_path: Path, monkeypatch, err):
        disk = tmp_path / "vm01_disk01.qcow2"
        disk.write_bytes(b"data")
        identity = file_identities([str(disk)])[str(disk)]

        def refuse(src, dst, *args, **kwargs):
            raise OSError(err, os.strerror(err))

        monkeypatch.setattr(os, "rename", refuse)

        with pytest.raises(OSError) as raised:
            remove_if_unchanged(str(disk), identity)

        # the original error, not one from the cleanup
        assert raised.value.errno == err
        assert disk.read_bytes() == b"data"
        assert sorted(p.name for p in tmp_path.iterdir()) == [disk.name]

    def test_a_file_already_gone_leaves_no_debris(
            self, tmp_path: Path, monkeypatch):
        disk = tmp_path / "vm01_disk01.qcow2"

        def gone(src, dst, *args, **kwargs):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))

        monkeypatch.setattr(os, "rename", gone)

        assert remove_if_unchanged(str(disk), (1, 2)) == ("gone", None)
        assert list(tmp_path.iterdir()) == []

    def test_a_file_named_through_a_symlink_and_dotdot_is_removed(
            self, tmp_path: Path):
        """``link/..`` is the directory above the link's target. Since
        Python 3.12 ``tempfile.mkdtemp`` folds the ``..`` out of the name it
        returns, which then named a directory that did not exist: the file
        was reported gone and left, with the private directory beside it
        (#257)."""
        actual = tmp_path / "actual"
        (actual / "deep").mkdir(parents=True)
        (tmp_path / "link").symlink_to(actual / "deep",
                                       target_is_directory=True)
        disk = actual / "vm01_snapshot_s1.raw"
        disk.write_bytes(b"data")
        path = str(tmp_path / "link" / ".." / disk.name)
        identity = file_identities([path])[path]

        assert remove_if_unchanged(path, identity) == ("removed", None)
        assert sorted(p.name for p in actual.iterdir()) == ["deep"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["actual", "link"]

    def test_a_file_still_there_is_never_reported_gone(
            self, tmp_path: Path, monkeypatch):
        """The claim fails with FileNotFoundError when the private directory
        is gone too: the file stays where it was, a failed claim (#257)."""
        disk = tmp_path / "vm01_disk01.qcow2"
        disk.write_bytes(b"data")
        identity = file_identities([str(disk)])[str(disk)]
        rename = os.rename

        def vanished(src, dst, *args, **kwargs):
            os.rmdir(os.path.dirname(dst))
            return rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "rename", vanished)

        with pytest.raises(FileNotFoundError):
            remove_if_unchanged(str(disk), identity)

        assert disk.read_bytes() == b"data"
        assert sorted(p.name for p in tmp_path.iterdir()) == [disk.name]
