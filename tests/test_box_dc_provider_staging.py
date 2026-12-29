"""
``boxes/dc-provider-staging`` runs libvirt without sudo, on
``qemu:///system``. Its clone's disk is then root's alone, and the identity
pass, run as the user, could not open it: ``stage01`` booted with its
template's hostname and ssh host keys. The box forces ``sudo`` for
virt-sysprep, and for nothing else.
"""

from __future__ import annotations

import os

import pytest
from tests import test_provision_boxes as boxes

from boxman.providers.libvirt.clone_vm import CloneVM
from boxman.providers.libvirt.commands import (
    VirshCommand,
    VirtCloneCommand,
    VirtInstallCommand,
)
from boxman.utils.shell import ENGLISH

pytestmark = pytest.mark.unit

BOX = os.path.join(boxes.BOXES_DIR, "dc-provider-staging")


@pytest.fixture
def provider_config(monkeypatch) -> dict:
    """The box's libvirt block, as the box tests parse it."""
    # parse_box_config() sets it when it is unset, and would leave it set
    monkeypatch.setenv("BOXMAN_CONF_DIR", BOX)
    return boxes.parse_box_config(BOX)["provider"]["libvirt"]


def test_it_is_a_system_libvirt_run_without_sudo(provider_config):
    assert provider_config["uri"] == "qemu:///system"
    assert provider_config["use_sudo"] is False
    assert provider_config["force_sudo_commands"] == ["virt-sysprep"]


def test_the_identity_pass_of_its_clone_runs_under_sudo(
        fake_shell, tmp_path, provider_config):
    fake_shell.on("timeout")
    clone = CloneVM(
        src_vm_name="dc-staging-ubuntu-24.04-base-template",
        new_vm_name="stage01", info={}, workdir=str(tmp_path),
        provider_config=provider_config)
    clone.ssh_host_keys_policy = "off"      # the machine id alone
    clone.hostname_policy = "off"
    clone.run_identity_pass(clone.build_identity_plan())
    (call,) = fake_shell.calls
    assert call.command == (
        "timeout --signal=TERM --kill-after=10s 300s "
        "sudo -n virt-sysprep --domain=stage01 --operations=machine-id "
        "--keys-from-stdin --connect=qemu:///system")


def test_nothing_else_of_libvirt_does(provider_config):
    assert VirshCommand(provider_config).build_command("list") \
        == f"{ENGLISH} /usr/bin/virsh -c qemu:///system list"
    assert VirtCloneCommand(provider_config).build_command(name="stage01") \
        == "/usr/bin/virt-clone --name=stage01 --connect=qemu:///system"
    assert VirtInstallCommand(provider_config).tool_needs_sudo() is False
    assert VirshCommand(provider_config).sudo_prefix("qemu-img info x") == ""


def test_the_readme_lists_the_sudo_rule_it_needs():
    with open(os.path.join(BOX, "README.md"), encoding="utf-8") as readme:
        prerequisites = readme.read().split("## Prerequisites (host)")[1] \
            .split("\n## ")[0]
    assert "passwordless `sudo` for `virt-sysprep`" in prerequisites
    assert "force_sudo_commands: [virt-sysprep]" in prerequisites
