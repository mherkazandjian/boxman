"""Unit tests for boxman.providers.libvirt.iso_boot_vm.IsoBootVM."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from boxman.exceptions import (
    DomainExistsError,
    PartialInstallError,
    ProvisionError,
)
from boxman.providers.libvirt import direct_vm
from boxman.providers.libvirt.direct_vm import normalize_disk_size
from boxman.providers.libvirt.iso_boot_vm import IsoBootVM
from conftest import make_bare_manager
from fakes.sessions import session_double

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_pool_refresh(monkeypatch):
    """A create whose virt-install failed removes its boot disk and has the
    pools holding it refreshed: through this host's libvirt, were it real."""
    monkeypatch.setattr(direct_vm, "refresh_pools_holding",
                        lambda virsh, paths: [])


@pytest.fixture
def shell(fake_shell):
    """What a create runs, each of which works unless the test says
    otherwise: ``qemu-img create`` for the boot disk, then ``virt-install``."""
    fake_shell.on("qemu-img", "create")
    fake_shell.on("virt-install")
    return fake_shell


def _no_domain_was_left(shell) -> None:
    """libvirt has no domain by the VM's name: ``virsh domstate`` fails, and
    ``virsh list`` does not show it."""
    shell.on("virsh", "domstate", code=1)
    shell.on("virsh", "list")


def _iso_file(tmp_path: Path, name: str = "talos.iso") -> str:
    """An ISO that is there: the boot ISO is looked for before the boot
    disk is made (#294)."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return str(path)


def _make_iso_vm(tmp_path: Path, iso_path: str | None = None, **info_overrides) -> IsoBootVM:
    iso_path = iso_path or _iso_file(tmp_path)
    info = dict(
        memory=2048,
        vcpus=2,
        disk_size="20G",
        networks=[{"name": "default"}],
    )
    info.update(info_overrides)
    return IsoBootVM(
        vm_name="iso-test01",
        info=info,
        provider_config={"use_sudo": False, "uri": "qemu:///system"},
        workdir=str(tmp_path),
        iso_path=iso_path,
    )


class TestNormalizeDiskSize:
    def test_int_is_gib(self):
        assert normalize_disk_size(50) == "50G"

    def test_bare_numeric_string_is_gib(self):
        assert normalize_disk_size("50") == "50G"

    def test_unit_suffixed_passes_through(self):
        assert normalize_disk_size("51200M") == "51200M"
        assert normalize_disk_size("50G") == "50G"

    def test_none_and_empty_use_default(self):
        assert normalize_disk_size(None) == "20G"
        assert normalize_disk_size("") == "20G"
        assert normalize_disk_size(True) == "20G"


class TestBootDiskSize:
    def test_reads_disk_size_field(self, tmp_path):
        vm = _make_iso_vm(tmp_path, disk_size="50G")
        assert vm._boot_disk_size() == "50G"

    def test_int_disk_size_is_gib(self, tmp_path):
        vm = _make_iso_vm(tmp_path, disk_size=40)
        assert vm._boot_disk_size() == "40G"

    def test_defaults_to_20g_when_absent(self, tmp_path):
        vm = _make_iso_vm(tmp_path)
        vm.info.pop("disk_size", None)
        assert vm._boot_disk_size() == "20G"


class TestNetworks:
    def test_returns_raw_network_names(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[{"name": "talos-net"}])
        assert vm._networks() == ["talos-net"]

    def test_prefers_resolved_networks(self, tmp_path):
        vm = _make_iso_vm(
            tmp_path,
            networks=[{"name": "talos-net"}],
            _resolved_networks=["bprj__p__bprj__clstr__talos__clstr__talos-net"],
        )
        assert vm._networks() == ["bprj__p__bprj__clstr__talos__clstr__talos-net"]

    def test_defaults_to_default_when_no_networks(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[])
        assert vm._networks() == ["default"]


class TestIsoBootVMCreate:
    def test_create_success(self, shell, tmp_path):
        vm = _make_iso_vm(tmp_path)
        assert vm.create() is True
        assert [call.program for call in shell.calls] == [
            "qemu-img", "virt-install"]

    def test_virt_install_cmd_contains_cdrom_and_boot(self, shell, tmp_path):
        iso = _iso_file(tmp_path)
        vm = _make_iso_vm(tmp_path, iso_path=iso)
        vm.create()
        virt_install_call = shell.ran("virt-install").command
        assert f"--cdrom={iso}" in virt_install_call
        # hd first so an installed disk is preferred over re-running the installer
        assert "--boot=hd,cdrom" in virt_install_call

    def test_uses_resolved_network_name(self, shell, tmp_path):
        full = "bprj__p__bprj__clstr__talos__clstr__talos-net"
        vm = _make_iso_vm(tmp_path, _resolved_networks=[full])
        vm.create()
        virt_install_call = shell.ran("virt-install").command
        assert f"--network=network={full},model=virtio" in virt_install_call

    def test_iso_path_with_space_is_shell_quoted(self, shell, tmp_path):
        iso = _iso_file(tmp_path, "my isos/talos.iso")
        vm = _make_iso_vm(tmp_path, iso_path=iso)
        vm.create()
        virt_install_call = shell.ran("virt-install").command
        assert f"--cdrom='{iso}'" in virt_install_call

    def test_disk_size_in_qemu_img_cmd(self, shell, tmp_path):
        vm = _make_iso_vm(tmp_path, disk_size="50G")
        vm.create()
        qemu_img_call = shell.ran("qemu-img").command
        assert qemu_img_call.endswith(" 50G")

    def test_create_fails_on_qemu_img_error(self, shell, tmp_path):
        shell.on("qemu-img", "create", code=1, stderr="no space left")
        vm = _make_iso_vm(tmp_path)
        assert vm.create() is False
        assert [call.program for call in shell.calls] == ["qemu-img"]

    def test_create_fails_on_virt_install_error(self, shell, tmp_path):
        shell.on("virt-install", code=1, stderr="permission denied")
        _no_domain_was_left(shell)
        vm = _make_iso_vm(tmp_path)
        assert vm.create() is False
        # qemu-img, virt-install, then the two lookups of the domain
        assert [call.program for call in shell.calls] == [
            "qemu-img", "virt-install", "virsh", "virsh"]


class TestNetworkMacPinning:
    """``networks[].mac`` pins the first NIC's MAC at virt-install time."""

    def test_mac_from_raw_networks(self, tmp_path):
        vm = _make_iso_vm(
            tmp_path, networks=[{"name": "pvenet", "mac": "52:54:00:77:00:11"}])
        assert vm._network_specs() == [{"name": "pvenet", "mac": "52:54:00:77:00:11"}]
        assert vm._networks() == ["pvenet"]

    def test_mac_from_resolved_dict_entries(self, tmp_path):
        full = "bprj__p__bprj__clstr__pve__clstr__pvenet"
        vm = _make_iso_vm(
            tmp_path,
            networks=[{"name": "pvenet", "mac": "00:00:00:00:00:01"}],
            _resolved_networks=[{"name": full, "mac": "52:54:00:77:00:11"}],
        )
        assert vm._network_specs() == [{"name": full, "mac": "52:54:00:77:00:11"}]

    def test_resolved_string_entries_have_no_mac(self, tmp_path):
        vm = _make_iso_vm(tmp_path, _resolved_networks=["bprj__p__net"])
        assert vm._network_specs() == [{"name": "bprj__p__net", "mac": None}]

    def test_empty_resolved_and_raw_lists_fall_back_to_default(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[], _resolved_networks=[])
        assert vm._network_specs() == [{"name": "default", "mac": None}]

    def test_mac_is_passed_to_virt_install(self, shell, tmp_path):
        full = "bprj__p__bprj__clstr__pve__clstr__pvenet"
        vm = _make_iso_vm(
            tmp_path, _resolved_networks=[{"name": full, "mac": "52:54:00:77:00:11"}])
        vm.create()
        virt_install_call = shell.ran("virt-install").command
        assert (f"--network=network={full},model=virtio,mac=52:54:00:77:00:11"
                in virt_install_call)

    def test_no_mac_keeps_plain_network_arg(self, shell, tmp_path):
        vm = _make_iso_vm(tmp_path, _resolved_networks=[{"name": "n1", "mac": None}])
        vm.create()
        virt_install_call = shell.ran("virt-install").command
        assert "--network=network=n1,model=virtio" in virt_install_call
        assert ",mac=" not in virt_install_call


class TestDeclaredButUnresolvableNetworks:
    """#171 A4, the runtime half.

    `networks: [""]` passed validation, was skipped at resolution, and fell
    through to libvirt's shared `default` network with nothing reported --
    the libvirt twin of #164 NET-C1.
    """

    def test_a_declared_list_that_resolves_to_nothing_is_refused(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[""])
        with pytest.raises(ProvisionError, match="declared"):
            vm._networks()

    def test_the_refusal_names_the_vm_and_what_was_declared(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[{"mac": "52:54:00:0c:01:01"}])
        with pytest.raises(ProvisionError) as exc:
            vm._networks()
        assert vm.vm_name in str(exc.value)

    def test_an_omitted_list_still_selects_the_default_network(self, tmp_path):
        """`_resolve_iso_config` writes `_resolved_networks: []` even when no
        `networks:` was given, so an empty list must mean "ask the next
        source", not "declared and unresolvable"."""
        vm = _make_iso_vm(tmp_path, networks=[])
        assert vm._networks() == ["default"]

    def test_an_empty_resolved_list_falls_through_to_the_raw_names(self, tmp_path):
        vm = _make_iso_vm(tmp_path, networks=[{"name": "talos-net"}],
                          _resolved_networks=[])
        assert vm._networks() == ["talos-net"]

    def test_no_disk_is_created_when_the_networks_are_refused(self, shell, tmp_path):
        """The refusal has to come before qemu-img, or a rejected VM still
        leaves a boot disk behind."""
        vm = _make_iso_vm(tmp_path, networks=[""])
        with pytest.raises(ProvisionError):
            vm.create()
        assert shell.commands == [], "ran before the refusal"


class TestTheBootDiskIsDeclaredQcow2:
    """#171 C4. `format=` governs volume *creation*; for a file that already
    exists libvirt consults its pool record, and a stale one gave a qcow2 boot
    disk `<driver type='raw'>` -- the guest then saw a 64 GiB image as 197 KiB.
    `driver.type=qcow2` states it outright. Nothing covered it.
    """

    def test_virt_install_is_told_the_driver_type(self, shell, tmp_path):
        vm = _make_iso_vm(tmp_path)
        assert vm.create() is True

        cmd = " ".join(shell.commands)
        disk_args = [a for a in cmd.split() if a.startswith("--disk=")]
        assert disk_args, cmd
        assert "driver.type=qcow2" in disk_args[0], disk_args[0]

    def test_the_image_is_created_as_qcow2_too(self, shell, tmp_path):
        """The two have to agree: declaring qcow2 over a raw file is the same
        class of mismatch, pointing the other way."""
        vm = _make_iso_vm(tmp_path)
        vm.create()

        qemu_img = shell.ran("qemu-img").command
        assert "qemu-img create" in qemu_img
        assert "-f qcow2" in qemu_img, qemu_img


class TestEveryCdromReachesTheInstaller:
    """G1: a cdroms: entry after the boot ISO was attached by the configure
    step, once virt-install had started the installer, and so reached only
    the persistent definition (libvirt cannot hot-plug a SATA/IDE drive). An
    installer that needs a second medium (Windows Setup: drivers, an answer
    file) never saw it."""

    @staticmethod
    def _iso(tmp_path, name):
        path = tmp_path / name
        path.write_bytes(b"")
        return str(path)

    def _vm(self, tmp_path, *extra):
        boot = self._iso(tmp_path, "boot.iso")
        return _make_iso_vm(tmp_path, iso_path=boot,
                            cdroms=[{"name": "boot", "source": boot}, *extra])

    @staticmethod
    def _virt_install(shell):
        return shell.ran("virt-install").command

    def test_extra_cdroms_go_to_virt_install_in_declared_order(self, shell, tmp_path):
        drivers = self._iso(tmp_path, "drivers.iso")
        answer = self._iso(tmp_path, "answer.iso")
        vm = self._vm(tmp_path, {"name": "drivers", "source": drivers},
                      {"source": answer})
        assert vm.create() is True
        cmd = self._virt_install(shell)
        positions = [cmd.index(arg) for arg in (
            "--cdrom=",
            f"--disk=path={drivers},device=cdrom,readonly=on",
            f"--disk=path={answer},device=cdrom,readonly=on")]
        assert positions == sorted(positions)

    def test_the_boot_iso_is_not_attached_twice(self, shell, tmp_path):
        vm = self._vm(tmp_path)
        vm.create()
        cmd = self._virt_install(shell)
        assert cmd.count(vm.iso_path) == 1
        assert "device=cdrom" not in cmd

    def test_an_explicit_target_and_its_bus_are_passed(self, shell, tmp_path):
        sata = self._iso(tmp_path, "sata.iso")
        ide = self._iso(tmp_path, "ide.iso")
        vm = self._vm(tmp_path, {"source": sata, "target": "sdc"},
                      {"source": ide, "target": "hdd"})
        vm.create()
        cmd = self._virt_install(shell)
        assert f"path={sata},device=cdrom,readonly=on,target.dev=sdc,target.bus=sata" in cmd
        assert f"path={ide},device=cdrom,readonly=on,target.dev=hdd,target.bus=ide" in cmd

    def test_a_missing_iso_is_refused_before_the_boot_disk_is_made(self, shell, tmp_path):
        vm = self._vm(tmp_path, {"name": "drivers",
                                 "source": str(tmp_path / "absent.iso")})
        with pytest.raises(ProvisionError, match="absent.iso"):
            vm.create()
        assert shell.commands == []

    def test_an_unresolved_entry_is_refused(self, tmp_path):
        vm = self._vm(tmp_path, {"name": "drivers"})
        with pytest.raises(ProvisionError, match="no resolved source"):
            vm._media_args()


class TestTheConfigureStepLeavesIsoBootCdromsAlone:
    """IsoBootVM hands every cdrom to virt-install, so the configure step
    that follows the create must not attach them a second time."""

    @staticmethod
    def _configure(vm_info):
        mgr = make_bare_manager({"project": "demo", "clusters": {
            "c1": {"workdir": "/tmp/ws", "vms": {"vm1": vm_info}}}}, session=session_double())
        mgr.provider.has_managed_save.return_value = False
        mgr.cache = MagicMock()
        mgr.cache.projects = {}
        mgr._configure_and_start_vm(
            "c1", mgr.config["clusters"]["c1"], "vm1", vm_info)
        return mgr.provider

    def test_an_iso_boot_vm_gets_none_attached_after_create(self):
        provider = self._configure({
            "boot_order": ["cdrom", "hd"],
            "_resolved_iso_path": "/c/boot.iso",
            "cdroms": [{"name": "boot", "source": "/c/boot.iso"},
                       {"name": "drivers", "source": "/c/drivers.iso"}],
        })
        provider.configure_vm_cdroms.assert_not_called()

    def test_a_cloned_vm_still_gets_its_cdroms_attached(self):
        cdroms = [{"name": "tools", "source": "/c/tools.iso"}]
        provider = self._configure({"cdroms": cdroms})
        provider.configure_vm_cdroms.assert_called_once()
        assert provider.configure_vm_cdroms.call_args.kwargs["cdroms"] == cdroms


class TestTheGuestAgentChannel:
    """G3: virt-install adds the qemu-guest-agent channel only for OSes it
    knows ship virtio-serial, so a Windows guest had none and `boxman
    storage trim` and agent IP lookup failed on it."""

    CHANNEL = "--channel=unix,target.type=virtio,name=org.qemu.guest_agent.0"

    def test_every_direct_install_vm_gets_one(self, shell, tmp_path):
        vm = _make_iso_vm(tmp_path)
        vm.create()
        assert shell.ran("virt-install").command.count(self.CHANNEL) == 1

    def test_one_the_box_adds_itself_is_not_doubled(self, shell, tmp_path):
        own = "--channel unix,target_type=virtio,name=org.qemu.guest_agent.0"
        vm = _make_iso_vm(tmp_path, virt_install_extra_args=[own])
        vm.create()
        cmd = shell.ran("virt-install").command
        assert cmd.count("org.qemu.guest_agent.0") == 1
        assert own in cmd


class TestThereIsNoInstallPhase:
    """G2: `--cdrom` alone made virt-install run an install phase, whose
    definition boots the CD-ROM only and has on_reboot=destroy. With
    boxman's --wait=0 nothing restarted it, so the guest stayed off after
    its installer's first reboot (Windows Setup's, 85 s in)."""

    def test_virt_install_is_told_not_to_run_one(self, shell, tmp_path):
        _make_iso_vm(tmp_path).create()
        assert "--install=no_install=yes" in shell.ran("virt-install").command

    def test_the_iso_stays_a_cdrom_so_the_os_is_still_detected(self, shell, tmp_path):
        """virt-install detects the OS only from `--cdrom`/`--location`
        media; the same ISO as a CD-ROM `--disk` lost the OS id, and with it
        Windows' localtime clock (virt-install dry run)."""
        iso = _iso_file(tmp_path)
        _make_iso_vm(tmp_path, iso_path=iso).create()
        cmd = shell.ran("virt-install").command
        assert f"--cdrom={iso}" in cmd
        assert "--os-variant=detect=on,require=off" in cmd
        assert "device=cdrom" not in cmd


class TestOsVariant:
    """G4: virt-install detects the OS with the host's osinfo-db, and two
    hosts read the same Windows Server 2022 ISO as 2022 and as 2025.
    `os_variant:` names it, as a template's does."""

    def test_one_given_is_passed_instead_of_detection(self, shell, tmp_path):
        _make_iso_vm(tmp_path, os_variant="win2k22").create()
        cmd = shell.ran("virt-install").command
        assert "--os-variant=win2k22" in cmd
        assert "detect=on" not in cmd

    def test_it_is_shell_quoted(self, shell, tmp_path):
        _make_iso_vm(tmp_path, os_variant="win2k22; true").create()
        assert "--os-variant='win2k22; true'" in shell.ran("virt-install").command


class TestAFailedInstallThatLeftItsDomain:
    """A virt-install that failed after defining the domain (a --wait that
    ran out) was retried four more times. Each retry failed on the name
    being in use, and those errors were what the operator saw."""

    FAILED = "Domain installation does not appear to have been successful."
    TIMED_OUT = ("Installation has exceeded specified time limit. "
                 "Exiting application.")

    def test_it_raises_with_virt_install_s_own_words(self, shell, tmp_path):
        shell.on("virt-install", code=1, stderr=self.FAILED)
        # the domain is there
        shell.on("virsh", "domstate")
        with pytest.raises(PartialInstallError) as exc:
            _make_iso_vm(tmp_path).create()
        assert self.FAILED in str(exc.value)
        assert "boxman destroy" in str(exc.value)

    def test_a_timeout_reported_on_stdout_is_in_the_message(self, shell, tmp_path):
        """virt-install prints why a --wait gave up to stdout; stderr held
        only osinfo warnings (seen on a real `--wait=1`)."""
        shell.on("virt-install", code=1, stdout=self.TIMED_OUT,
                 stderr="WARNING  Using --osinfo generic")
        shell.on("virsh", "domstate")
        with pytest.raises(PartialInstallError, match="exceeded specified time"):
            _make_iso_vm(tmp_path).create()

    def test_the_domain_is_looked_up_by_the_vm_s_name(self, shell, tmp_path):
        shell.on("virt-install", code=1, stderr=self.FAILED)
        # nor does `virsh list` show a domain by that name
        _no_domain_was_left(shell)
        # no domain: an ordinary failure, which the caller may retry
        assert _make_iso_vm(tmp_path).create() is False
        lookup = shell.ran("virsh", "domstate")
        assert lookup is shell.calls[2]
        assert lookup.argv[-1] == "iso-test01"

    def test_it_is_not_retried(self, monkeypatch):
        from boxman.manager_parts import vms

        sleeps: list = []
        monkeypatch.setattr(vms.time, "sleep", sleeps.append)
        provider = session_double()
        provider.clone_vm.side_effect = PartialInstallError(self.FAILED)

        with pytest.raises(PartialInstallError):
            vms._clone_with_retry(provider, {"workdir": "/w"},
                                  {"boot_order": ["cdrom", "hd"]}, "win01")

        assert provider.clone_vm.call_count == 1
        assert sleeps == []


class TestANameTakenBeforeVirtInstallRan:
    """A domain by the VM's name that was already defined: virt-install
    refuses the name before it defines anything, so this is not a partial
    install of this run, as the message used to say."""

    IN_USE = "ERROR    Guest name 'iso-test01' is already in use."
    #: what virt-install prints after the refusal, as after any failed
    #: install (seen on a real one)
    ADVICE = ("Domain installation does not appear to have been successful.\n"
              "If it was, you can restart your domain by running:\n"
              "  virsh --connect qemu:///system start iso-test01\n"
              "otherwise, please restart your installation.")

    def test_it_raises_saying_so(self, shell, tmp_path):
        shell.on("virt-install", code=1, stderr=self.IN_USE)
        with pytest.raises(DomainExistsError) as exc:
            _make_iso_vm(tmp_path).create()
        assert "already defined" in str(exc.value)
        assert "Guest name 'iso-test01' is already in use" in str(exc.value)
        # qemu-img and virt-install only: no domain lookup is needed
        assert [call.program for call in shell.calls] == [
            "qemu-img", "virt-install"]

    def test_virt_install_s_advice_to_start_the_domain_is_left_out(
            self, shell, tmp_path):
        """The domain may be another run's: the message says when to
        destroy it, and passes on no advice to start it."""
        shell.on("virt-install", code=1,
                 stderr=f"{self.IN_USE}\n{self.ADVICE}")
        vm = _make_iso_vm(tmp_path)
        vm.logger = MagicMock()
        with pytest.raises(DomainExistsError) as exc:
            vm.create()
        message = str(exc.value)
        assert "restart your domain" not in message
        assert "virsh" not in message
        assert "If an earlier run left it" in message
        assert "If another run is still using it" in message
        # nor is it logged on the way
        vm.logger.error.assert_not_called()

    def test_a_disk_in_use_is_not_taken_for_it(self, shell, tmp_path):
        shell.on("virt-install", code=1,
                 stderr="ERROR    Disk /x.iso is already in use by other "
                        "guests ['other'].")
        _no_domain_was_left(shell)
        assert _make_iso_vm(tmp_path).create() is False

    def test_it_is_not_retried(self, monkeypatch):
        from boxman.manager_parts import vms

        sleeps: list = []
        monkeypatch.setattr(vms.time, "sleep", sleeps.append)
        provider = session_double()
        provider.clone_vm.side_effect = DomainExistsError(self.IN_USE)

        with pytest.raises(DomainExistsError):
            vms._clone_with_retry(provider, {"workdir": "/w"},
                                  {"boot_order": ["cdrom", "hd"]}, "win01")

        assert provider.clone_vm.call_count == 1
        assert sleeps == []
