"""
Unit tests for boxman.providers.libvirt.bare_vm.BareVM.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boxman.providers.libvirt.bare_vm import BareVM

pytestmark = pytest.mark.unit


@pytest.fixture
def shell(fake_shell):
    """What a create runs, each of which works unless the test says
    otherwise: ``qemu-img create`` for the boot disk, then ``virt-install``."""
    fake_shell.on("qemu-img", "create")
    fake_shell.on("virt-install")
    return fake_shell


def _make_bare_vm(tmp_path: Path, **info_overrides) -> BareVM:
    info = dict(
        memory=2048,
        vcpus=2,
        disk_size='20G',
        networks=[{'name': 'default'}],
    )
    info.update(info_overrides)
    return BareVM(
        vm_name="pxe-test01",
        info=info,
        provider_config={"use_sudo": False, "uri": "qemu:///system"},
        workdir=str(tmp_path),
    )


class TestBootDiskSize:

    def test_reads_disk_size_field(self, tmp_path):
        vm = _make_bare_vm(tmp_path, disk_size='40G')
        assert vm._boot_disk_size() == '40G'

    def test_int_disk_size_is_gib(self, tmp_path):
        vm = _make_bare_vm(tmp_path, disk_size=30)
        assert vm._boot_disk_size() == '30G'

    def test_defaults_to_20g_when_absent(self, tmp_path):
        vm = _make_bare_vm(tmp_path)
        vm.info.pop('disk_size', None)
        assert vm._boot_disk_size() == '20G'


class TestNetworks:

    def test_returns_raw_network_names(self, tmp_path):
        vm = _make_bare_vm(tmp_path, networks=[{'name': 'mgmt'}])
        assert vm._networks() == ['mgmt']

    def test_prefers_resolved_networks(self, tmp_path):
        vm = _make_bare_vm(
            tmp_path, networks=[{'name': 'mgmt'}], _resolved_networks=['bprj__p__mgmt'])
        assert vm._networks() == ['bprj__p__mgmt']

    def test_defaults_to_default_when_no_networks(self, tmp_path):
        vm = _make_bare_vm(tmp_path, networks=[])
        assert vm._networks() == ['default']


class TestBareVMCreate:

    def test_create_success(self, shell, tmp_path):
        vm = _make_bare_vm(tmp_path)
        result = vm.create()
        assert result is True
        assert [call.program for call in shell.calls] == [
            "qemu-img", "virt-install"]

    def test_create_fails_on_qemu_img_error(self, shell, tmp_path):
        shell.on("qemu-img", "create", code=1, stderr="no space left")
        vm = _make_bare_vm(tmp_path)
        result = vm.create()
        assert result is False
        # stops after qemu-img failure
        assert [call.program for call in shell.calls] == ["qemu-img"]

    def test_create_fails_on_virt_install_error(self, shell, tmp_path,
                                                monkeypatch):
        shell.on("virt-install", code=1, stderr="virt-install error")
        # then `virsh domstate` and `virsh list`, which find no domain left
        # behind; the boot disk then goes, and the pools holding it are
        # refreshed (through this host's libvirt, were it real)
        shell.on("virsh", "domstate", code=1)
        shell.on("virsh", "list")
        vm = _make_bare_vm(tmp_path)
        monkeypatch.setattr(
            "boxman.providers.libvirt.direct_vm.refresh_pools_holding",
            lambda virsh, paths: [])
        result = vm.create()
        assert result is False
        assert [call.program for call in shell.calls] == [
            "qemu-img", "virt-install", "virsh", "virsh"]

    def test_qemu_img_command_contains_disk_path(self, shell, tmp_path):
        vm = _make_bare_vm(tmp_path, disk_size='30G')
        vm.create()
        first_call_cmd = shell.ran("qemu-img").command
        assert "qemu-img create" in first_call_cmd
        assert "30G" in first_call_cmd
        assert "pxe-test01.qcow2" in first_call_cmd

    def test_virt_install_command_contains_pxe_flags(self, shell, tmp_path):
        vm = _make_bare_vm(tmp_path)
        vm.create()
        second_call_cmd = shell.ran("virt-install").command
        assert "--boot=network,hd" in second_call_cmd
        assert "--noautoconsole" in second_call_cmd
        assert "--wait=0" in second_call_cmd


class TestNetworkMacPinning:
    """PXE VMs inherit ``networks[].mac`` from DirectInstallVM, so a Cobbler
    DHCP reservation can be matched deterministically."""

    def test_mac_passthrough(self, tmp_path):
        vm = _make_bare_vm(tmp_path, networks=[{'name': 'mgmt', 'mac': '52:54:00:0c:01:01'}])
        assert vm._network_specs() == [{'name': 'mgmt', 'mac': '52:54:00:0c:01:01'}]
        assert vm._networks() == ['mgmt']

    def test_mac_reaches_virt_install(self, shell, tmp_path):
        vm = _make_bare_vm(
            tmp_path,
            _resolved_networks=[{'name': 'bprj__p__mgmt', 'mac': '52:54:00:0c:01:01'}])
        vm.create()
        cmd = shell.ran("virt-install").command
        assert "--network=network=bprj__p__mgmt,model=virtio,mac=52:54:00:0c:01:01" in cmd


def test_a_pxe_vm_gets_the_guest_agent_channel_too(shell, tmp_path):
    """G3 is fixed in DirectInstallVM, so PXE VMs share it."""
    _make_bare_vm(tmp_path).create()
    assert ("--channel=unix,target.type=virtio,name=org.qemu.guest_agent.0"
            in shell.ran("virt-install").command)


def test_a_pxe_vm_can_name_its_os_variant(shell, tmp_path):
    """There is no install medium to detect a PXE guest's OS from, so
    `os_variant:` is the only way to give virt-install one (G4)."""
    _make_bare_vm(tmp_path, os_variant="rocky9").create()
    assert "--os-variant=rocky9" in shell.ran("virt-install").command
