"""
An ISO-boot VM's install media, and the boot disk a failed create leaves
(#294, finding 7).

A ``cdroms:`` ``source:`` of ``~/isos/installer.iso`` reached
virt-install's ``--cdrom`` as written: the other CD-ROMs were expanded and
checked, the boot ISO neither. virt-install looked for it under the current
directory and failed, the failure was retried four more times, and the
empty boot disk the attempts had used outlived the run, so the next one
refused it as something already at its path.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest
from tests.conftest import make_bare_manager

from boxman.exceptions import ProvisionError
from boxman.manager_parts import vms
from boxman.providers.libvirt import direct_vm
from boxman.providers.libvirt.bare_vm import BareVM
from boxman.providers.libvirt.iso_boot_vm import IsoBootVM
from boxman.providers.libvirt.session import LibVirtSession
from fakes.sessions import session_double
from fakes.shell import FakeShell

pytestmark = pytest.mark.unit

VM = "bprj__p__bprj_c_iso01"
PROVIDER = {"use_sudo": False, "uri": "qemu:///system"}

#: what virt-install said of a boot ISO given as ``~/isos/installer.iso``
MEDIA_FAILED = (
    "ERROR    Validating install media '~/isos/installer.iso' failed: Could "
    "not start storage pool: cannot open directory '/work/~/isos': No such "
    "file or directory")


@contextlib.contextmanager
def _a_create_that_works():
    """``qemu-img create`` makes the boot disk and ``virt-install`` defines
    the domain."""
    with FakeShell() as shell:
        shell.on("qemu-img", "create")
        shell.on("virt-install")
        yield shell


@pytest.fixture
def shell():
    """The commands of a create that works."""
    with _a_create_that_works() as shell:
        yield shell


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home directory of the test's own, with an ISO in it."""
    home = tmp_path / "home"
    (home / "isos").mkdir(parents=True)
    (home / "isos" / "installer.iso").write_bytes(b"")
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def _forget_the_boot_disks_made():
    yield
    for fd in direct_vm._boot_disks_made.values():
        os.close(fd)
    direct_vm._boot_disks_made.clear()


@pytest.fixture(autouse=True)
def refreshed(monkeypatch: pytest.MonkeyPatch) -> list:
    """The pool refreshes asked for: the real one asks this host's libvirt."""
    calls: list = []
    monkeypatch.setattr(direct_vm, "refresh_pools_holding",
                        lambda virsh, paths: calls.append(list(paths)) or [],
                        raising=False)
    return calls


def _manager(**vm_info):
    mgr = make_bare_manager({"project": "p", "clusters": {"c": {"vms": {
        "iso01": {"boot_order": ["cdrom", "hd"], **vm_info}}}}})
    mgr.app_config = {}
    return mgr


def _iso_vm(workdir: Path, iso_path: str, **info) -> IsoBootVM:
    return IsoBootVM(vm_name=VM,
                     info={"memory": 2048, "vcpus": 2,
                           "networks": ["default"], **info},
                     provider_config=PROVIDER, workdir=str(workdir),
                     iso_path=iso_path)


def _fresh_process() -> None:
    """What a later run starts with: no boot disk held open."""
    for fd in direct_vm._boot_disks_made.values():
        os.close(fd)
    direct_vm._boot_disks_made.clear()


class TestEveryCdromsSourceIsResolvedToOnePath:

    def test_a_tilde_in_the_boot_iso_is_expanded(self, home):
        mgr = _manager(cdroms=[{"source": "~/isos/installer.iso",
                                "install_only": True}])

        mgr._resolve_iso_config()

        vm = mgr.config["clusters"]["c"]["vms"]["iso01"]
        iso = str(home / "isos" / "installer.iso")
        assert vm["_resolved_iso_path"] == iso
        assert vm["cdroms"] == [{"source": iso, "install_only": True}]

    def test_and_in_every_other_cdrom(self, home):
        result = _manager()._inject_resolved_iso(
            {"boot_order": ["cdrom", "hd"],
             "cdroms": [{"name": "installer", "source": "/isos/installer.iso"},
                        {"name": "drivers", "source": "~/isos/drivers.iso",
                         "target": "sdc"}]},
            {})

        assert result["cdroms"][1] == {
            "name": "drivers", "source": str(home / "isos" / "drivers.iso"),
            "target": "sdc"}

    def test_a_relative_source_is_taken_from_the_current_directory(
            self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        result = _manager()._inject_resolved_iso(
            {"boot_order": ["cdrom", "hd"],
             "cdroms": [{"source": "isos/installer.iso"}]},
            {})

        assert result["_resolved_iso_path"] == str(
            tmp_path / "isos" / "installer.iso")

    def test_update_resolves_them_the_same_way(self, home):
        mgr = _manager(cdroms=[{"source": "~/isos/installer.iso"}])

        assert mgr._normalize_cdroms_for_update({VM}) == {}

        vm = mgr.config["clusters"]["c"]["vms"]["iso01"]
        assert vm["cdroms"] == [
            {"source": str(home / "isos" / "installer.iso")}]


class TestTheBootIsoReachesVirtInstallExpanded:

    def test_a_tilde_path_is_given_to_cdrom_expanded(self, shell, home,
                                                     tmp_path):
        vm = _iso_vm(tmp_path / "wd", "~/isos/installer.iso",
                     cdroms=[{"source": "~/isos/installer.iso"}])

        assert vm.create() is True

        install = shell.ran("virt-install").command
        assert f"--cdrom={home}/isos/installer.iso " in install
        assert "~" not in install

    def test_the_boot_iso_spelt_two_ways_is_given_once(self, shell, home,
                                                       tmp_path):
        iso = str(home / "isos" / "installer.iso")
        vm = _iso_vm(tmp_path / "wd", iso,
                     cdroms=[{"source": "~/isos/installer.iso"}])

        vm.create()

        install = shell.ran("virt-install").command
        assert install.count(iso) == 1
        assert "device=cdrom" not in install


class TestAMissingBootIsoIsRefusedBeforeTheBootDisk:

    def test_it_names_the_vm_and_the_path(self, shell, home, tmp_path):
        wd = tmp_path / "wd"

        with pytest.raises(ProvisionError) as raised:
            _iso_vm(wd, "~/isos/missing.iso",
                    cdroms=[{"source": "~/isos/missing.iso"}]).create()

        message = str(raised.value)
        assert f"vm {VM}: the boot ISO does not exist" in message
        assert str(home / "isos" / "missing.iso") in message
        # neither qemu-img nor virt-install ran, and nothing was made
        assert shell.commands == []
        assert not wd.exists() or list(wd.iterdir()) == []

    def test_a_directory_in_its_place_is_refused_too(self, shell, home,
                                                     tmp_path):
        with pytest.raises(ProvisionError, match="is a directory"):
            _iso_vm(tmp_path / "wd", "~/isos").create()
        assert shell.commands == []

    def test_one_this_user_cannot_look_up_is_left_to_virt_install(
            self, shell, home, tmp_path):
        """virt-install may run as root, and open what boxman cannot."""
        locked = home / "locked"
        locked.mkdir()
        (locked / "installer.iso").write_bytes(b"")
        locked.chmod(0)
        try:
            assert _iso_vm(tmp_path / "wd",
                           str(locked / "installer.iso")).create() is True
        finally:
            locked.chmod(0o755)
        assert (f"--cdrom={locked}/installer.iso "
                in shell.ran("virt-install").command)


class TestARefusedIsoIsNotRetried:
    """A refusal that comes from the configuration is the same on every
    attempt; retried, it cost four more attempts and 20 s of sleeps."""

    def _clone(self, vm_info: dict, workdir: Path, monkeypatch):
        sleeps: list = []
        monkeypatch.setattr(vms.time, "sleep", sleeps.append)
        session = LibVirtSession(config={"provider": {"libvirt": PROVIDER}})
        with FakeShell() as shell, pytest.raises(ProvisionError) as raised:
            # as on the ~ path, and with no domain left defined after it
            shell.on("qemu-img", "create")
            shell.on("virt-install", code=1, stderr=MEDIA_FAILED)
            shell.on("virsh", "domstate", code=1, stderr=MEDIA_FAILED)
            shell.on("virsh", "list")
            vms._clone_with_retry(session, {"workdir": str(workdir)},
                                  vm_info, VM)
        return raised.value, sleeps, shell

    def test_a_missing_boot_iso_fails_on_the_first_attempt(
            self, home, tmp_path, monkeypatch):
        missing = str(home / "isos" / "missing.iso")
        error, sleeps, shell = self._clone(
            {"boot_order": ["cdrom", "hd"], "networks": ["default"],
             "_resolved_iso_path": missing,
             "cdroms": [{"source": missing}]},
            tmp_path / "wd", monkeypatch)

        assert sleeps == []
        assert missing in str(error)
        assert shell.commands == []
        assert not (tmp_path / "wd").exists()

    def test_and_so_does_a_missing_extra_cdrom(self, home, tmp_path,
                                               monkeypatch):
        iso = str(home / "isos" / "installer.iso")
        error, sleeps, shell = self._clone(
            {"boot_order": ["cdrom", "hd"], "networks": ["default"],
             "_resolved_iso_path": iso,
             "cdroms": [{"source": iso},
                        {"name": "drivers",
                         "source": str(home / "isos" / "drivers.iso")}]},
            tmp_path / "wd", monkeypatch)

        assert sleeps == []
        assert "drivers.iso" in str(error)
        assert shell.commands == []

    def test_a_refused_install_is_not_retried(self, monkeypatch):
        from boxman.exceptions import InstallRefusedError

        sleeps: list = []
        monkeypatch.setattr(vms.time, "sleep", sleeps.append)
        provider = session_double()
        provider.clone_vm.side_effect = InstallRefusedError(
            f"vm {VM}: the boot ISO does not exist: /isos/missing.iso")

        with pytest.raises(InstallRefusedError):
            vms._clone_with_retry(provider, {"workdir": "/w"},
                                  {"boot_order": ["cdrom", "hd"]}, VM)

        assert provider.clone_vm.call_count == 1
        assert sleeps == []


class TestTheBootDiskOfAFailedCreate:
    """virt-install failed before it defined the domain: the empty boot
    disk this run made is no one's, and the next run must be able to make
    it again."""

    @staticmethod
    @contextlib.contextmanager
    def _failing(listed: bool | None = False, defined: bool = False,
                 said: str = MEDIA_FAILED):
        """The commands of a create whose virt-install fails. libvirt then
        has the domain (*defined*); or lists the domain by its name
        (*listed* true), lists none by it (false), or cannot be asked
        (None)."""
        with FakeShell() as shell:
            shell.on("qemu-img", "create")
            shell.on("virt-install", code=1, stderr=said)
            shell.on("virsh", "domstate", code=0 if defined else 1)
            if listed is None:
                shell.on("virsh", "list", code=1, stderr="failed to connect")
            else:
                shell.on("virsh", "list", stdout="other-vm\n"
                         + (f"{VM}\n" if listed else ""))
            yield shell

    @staticmethod
    def _paths(home: Path, tmp_path: Path) -> tuple[Path, Path, str]:
        wd = tmp_path / "wd"
        return wd, wd / f"{VM}.qcow2", str(home / "isos" / "installer.iso")

    def test_it_is_removed_when_libvirt_lists_no_domain_by_its_name(
            self, home, tmp_path, refreshed):
        wd, disk, iso = self._paths(home, tmp_path)

        with self._failing():
            assert _iso_vm(wd, iso).create() is False

        assert os.listdir(wd) == []
        assert refreshed == [[str(disk)]]
        # and let go of: nothing holds the removed image open
        assert str(disk) not in direct_vm._boot_disks_made

    def test_the_next_run_makes_it_again(self, home, tmp_path):
        wd, disk, iso = self._paths(home, tmp_path)
        with self._failing():
            assert _iso_vm(wd, iso).create() is False
        _fresh_process()

        with _a_create_that_works():
            assert _iso_vm(wd, iso).create() is True

        assert disk.is_file()

    def test_it_is_removed_when_virt_install_refused_the_name(
            self, home, tmp_path):
        """virt-install refuses a name in use before it defines anything."""
        wd, disk, iso = self._paths(home, tmp_path)
        in_use = f"ERROR    Guest name '{VM}' is already in use."

        with self._failing(said=in_use), \
                pytest.raises(ProvisionError, match="already defined"):
            _iso_vm(wd, iso).create()

        assert not disk.exists()

    def test_a_pxe_vm_s_is_removed_too(self, tmp_path):
        wd = tmp_path / "wd"
        vm = BareVM(vm_name=VM, info={"networks": ["default"]},
                    provider_config=PROVIDER, workdir=str(wd))

        with self._failing(said="ERROR x"):
            assert vm.create() is False

        assert os.listdir(wd) == []

    def test_no_attempt_of_a_retried_create_leaves_its_disk(
            self, home, tmp_path, monkeypatch):
        wd, disk, iso = self._paths(home, tmp_path)
        monkeypatch.setattr(vms.time, "sleep", lambda _s: None)
        session = LibVirtSession(config={"provider": {"libvirt": PROVIDER}})

        with self._failing() as shell, \
                pytest.raises(RuntimeError):
            vms._clone_with_retry(
                session, {"workdir": str(wd)},
                {"boot_order": ["cdrom", "hd"], "networks": ["default"],
                 "_resolved_iso_path": iso, "cdroms": [{"source": iso}]},
                VM)

        installs = shell.runs("virt-install")
        assert len(installs) == 5
        assert os.listdir(wd) == []

    def test_it_is_kept_when_libvirt_cannot_be_asked(self, home, tmp_path,
                                                     refreshed):
        """A domain virt-install may have defined would use it; a retry in
        this process takes it over."""
        wd, disk, iso = self._paths(home, tmp_path)

        with self._failing(listed=None):
            assert _iso_vm(wd, iso).create() is False
        assert disk.is_file()
        assert refreshed == []

        with _a_create_that_works() as shell:
            assert _iso_vm(wd, iso).create() is True
        assert shell.runs("qemu-img") == []

    def test_it_is_kept_when_the_listing_shows_the_domain(self, home,
                                                          tmp_path):
        wd, disk, iso = self._paths(home, tmp_path)

        with self._failing(listed=True):
            assert _iso_vm(wd, iso).create() is False

        assert disk.is_file()

    def test_it_is_kept_with_the_domain_virt_install_left_defined(
            self, home, tmp_path):
        wd, disk, iso = self._paths(home, tmp_path)

        with self._failing(defined=True), \
                pytest.raises(ProvisionError, match="left as it is"):
            _iso_vm(wd, iso).create()

        assert disk.is_file()

    def test_a_file_put_in_its_place_meanwhile_is_left_as_it_is(
            self, home, tmp_path, refreshed):
        wd, disk, iso = self._paths(home, tmp_path)

        def replaced_before_the_removal(call) -> str:
            disk.unlink()
            disk.write_bytes(b"someone else's")
            return "other-vm\n"

        with self._failing() as shell:
            shell.on("virsh", "list", does=replaced_before_the_removal)
            assert _iso_vm(wd, iso).create() is False

        assert disk.read_bytes() == b"someone else's"
        assert refreshed == []
