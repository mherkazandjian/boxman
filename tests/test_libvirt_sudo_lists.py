"""
``force_sudo_commands`` and ``sudo_skip_commands`` reach every libvirt tool.

The ``sudo`` of a command made through ``build_command()`` / ``execute()``
was ``use_sudo`` alone, so the two lists were read for shell commands only
and virsh, virt-install, virt-clone and virt-sysprep ignored them. With
``use_sudo: false``, ``force_sudo_commands: [virt-sysprep]`` -- the line the
docs give as their example -- still ran virt-sysprep as the user, who cannot
open a clone's root-owned disk, and the clone kept its template's identity.

The order is the one a shell command's ``sudo`` is decided by:
``force_sudo_commands``, then ``rm`` (never), then ``sudo_skip_commands``,
then ``use_sudo``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boxman.providers.libvirt.bare_vm import BareVM
from boxman.providers.libvirt.clone_vm import CloneVM
from boxman.providers.libvirt.cloudinit import CloudInitTemplate
from boxman.providers.libvirt.commands import (
    LibVirtCommandBase,
    VirshCommand,
    VirtCloneCommand,
    VirtInstallCommand,
    VirtSysprepCommand,
)
from boxman.utils.shell import ENGLISH

pytestmark = pytest.mark.unit

#: each tool, run through ``execute()`` as boxman runs it
RUN = {
    "virsh": lambda cfg: VirshCommand(cfg).execute("list", "--all"),
    "virt-install": lambda cfg: VirtInstallCommand(cfg).execute(name="vm01"),
    "virt-clone": lambda cfg: VirtCloneCommand(cfg).execute(
        original="base", name="vm01"),
    "virt-sysprep": lambda cfg: VirtSysprepCommand(cfg).execute(
        domain="vm01", operations="machine-id"),
}

#: the line each of those is, with no ``sudo``
WRITTEN = {
    "virsh": "virsh -c qemu:///system list --all",
    "virt-install": "virt-install --name=vm01 --connect=qemu:///system",
    "virt-clone": ("virt-clone --original=base --name=vm01 "
                   "--connect=qemu:///system"),
    "virt-sysprep": ("virt-sysprep --domain=vm01 --operations=machine-id "
                     "--connect=qemu:///system"),
}

#: and the ``sudo`` each takes: virt-sysprep's never asks for a password
SUDO = {"virsh": "sudo ", "virt-install": "sudo ", "virt-clone": "sudo ",
        "virt-sysprep": "sudo -n "}

#: what the line starts with, before any ``sudo``: virsh's English locale
FIRST = {"virsh": f"{ENGLISH} ", "virt-install": "", "virt-clone": "",
         "virt-sysprep": ""}

TOOLS = sorted(RUN)


def _ran(fake_shell, tool: str, **provider_config) -> str:
    """The line *tool* was run as under *provider_config*."""
    fake_shell.on(tool)
    RUN[tool](provider_config)
    (call,) = fake_shell.calls
    assert call.command.startswith(FIRST[tool])
    rest = call.command.removeprefix(FIRST[tool])
    assert call.sudo is rest.startswith("sudo ")
    return rest


@pytest.mark.parametrize("tool", TOOLS)
class TestEachTool:

    def test_the_force_list_puts_sudo_on_it_under_use_sudo_false(
            self, fake_shell, tool):
        assert _ran(fake_shell, tool, use_sudo=False,
                    force_sudo_commands=[tool]) == SUDO[tool] + WRITTEN[tool]

    def test_the_skip_list_takes_it_off_under_use_sudo_true(
            self, fake_shell, tool):
        assert _ran(fake_shell, tool, use_sudo=True,
                    sudo_skip_commands=[tool]) == WRITTEN[tool]

    @pytest.mark.parametrize("use_sudo", [False, True])
    def test_force_beats_skip(self, fake_shell, tool, use_sudo):
        assert _ran(fake_shell, tool, use_sudo=use_sudo,
                    force_sudo_commands=[tool],
                    sudo_skip_commands=[tool]) == SUDO[tool] + WRITTEN[tool]

    def test_a_force_list_that_names_the_others_leaves_it_alone(
            self, fake_shell, tool):
        others = [name for name in TOOLS if name != tool]
        assert _ran(fake_shell, tool, use_sudo=False,
                    force_sudo_commands=others) == WRITTEN[tool]

    def test_a_skip_list_that_names_the_others_leaves_it_alone(
            self, fake_shell, tool):
        others = [name for name in TOOLS if name != tool]
        assert _ran(fake_shell, tool, use_sudo=True,
                    sudo_skip_commands=others) == SUDO[tool] + WRITTEN[tool]

    @pytest.mark.parametrize("use_sudo", [False, True])
    def test_with_both_lists_empty_it_is_use_sudo_alone(
            self, fake_shell, tool, use_sudo):
        assert _ran(fake_shell, tool, use_sudo=use_sudo) == (
            (SUDO[tool] if use_sudo else "") + WRITTEN[tool])


class TestTheNameAToolGoesBy:
    """Its own, whatever its ``*_cmd`` is set to; and, as a shell command
    does, the basename of that command's first word."""

    def test_its_own_name_behind_an_interpreter(self, fake_shell):
        """The boxes run virt-install as ``/bin/python3 /usr/bin/virt-install``:
        its first word is python3."""
        fake_shell.on("python3", "/usr/bin/virt-install")
        VirtInstallCommand({
            "virt_install_cmd": "/bin/python3 /usr/bin/virt-install",
            "force_sudo_commands": ["virt-install"]}).execute(name="vm01")
        assert fake_shell.commands == [
            "sudo /bin/python3 /usr/bin/virt-install --name=vm01 "
            "--connect=qemu:///system"]

    def test_its_own_name_under_a_path(self, fake_shell):
        fake_shell.on("virsh")
        VirshCommand({"use_sudo": True, "virsh_cmd": "/opt/libvirt/bin/virsh",
                      "sudo_skip_commands": ["virsh"]}).execute("list")
        assert fake_shell.commands == [
            f"{ENGLISH} /opt/libvirt/bin/virsh -c qemu:///system list"]

    def test_its_own_name_when_the_binary_has_another(self, fake_shell):
        fake_shell.on("virsh-9")
        VirshCommand({"virsh_cmd": "/opt/bin/virsh-9",
                      "force_sudo_commands": ["virsh"]}).execute("list")
        assert fake_shell.commands == [
            f"{ENGLISH} sudo /opt/bin/virsh-9 -c qemu:///system list"]

    def test_the_first_word_of_its_command_too(self, fake_shell):
        fake_shell.on("virsh-9")
        VirshCommand({"virsh_cmd": "/opt/bin/virsh-9",
                      "force_sudo_commands": ["virsh-9"]}).execute("list")
        assert fake_shell.commands == [
            f"{ENGLISH} sudo /opt/bin/virsh-9 -c qemu:///system list"]

    def test_a_tool_does_not_go_by_another_tools_name(self):
        """What a shell command is decided by is its own first word, not the
        tool of the object asked."""
        virsh = VirshCommand({"force_sudo_commands": ["virsh"]})
        assert virsh.sudo_prefix("qemu-img info /d/a.qcow2") == ""
        assert virsh.sudo_prefix("virsh -c qemu:///system list") == "sudo "


class TestVirtSysprepNeverAsksForAPassword:
    """Its ``sudo`` is ``sudo -n``, from the force list as from ``use_sudo``,
    and ``timeout`` stays outside it."""

    @pytest.mark.parametrize("provider_config", [
        {"use_sudo": True},
        {"use_sudo": False, "force_sudo_commands": ["virt-sysprep"]},
    ], ids=["use_sudo", "the-force-list"])
    def test_under_its_timeout(self, fake_shell, provider_config):
        fake_shell.on("timeout")
        VirtSysprepCommand(provider_config).execute(
            domain="vm01", operations="machine-id", execution_timeout=300)
        assert fake_shell.commands == [
            "timeout --signal=TERM --kill-after=10s 300s "
            "sudo -n virt-sysprep --domain=vm01 --operations=machine-id "
            "--connect=qemu:///system"]

    def test_the_identity_pass_of_a_clone_runs_it_so(self, fake_shell, tmp_path):
        """The case the lists were ignored in: ``use_sudo: false`` with
        virt-sysprep forced."""
        fake_shell.on("timeout")
        clone = CloneVM(
            src_vm_name="template-base", new_vm_name="vm01", info={},
            workdir=str(tmp_path),
            provider_config={"use_sudo": False,
                             "force_sudo_commands": ["virt-sysprep"]})
        clone.ssh_host_keys_policy = "off"      # the machine id alone
        clone.hostname_policy = "off"
        clone.run_identity_pass(clone.build_identity_plan())
        (call,) = fake_shell.calls
        assert call.command == (
            "timeout --signal=TERM --kill-after=10s 300s "
            "sudo -n virt-sysprep --domain=vm01 --operations=machine-id "
            "--keys-from-stdin --connect=qemu:///system")


def _bare_vm(tmp_path: Path, **provider_config) -> BareVM:
    return BareVM(
        vm_name="pxe01",
        info={"memory": 2048, "vcpus": 2, "disk_size": "20G",
              "networks": [{"name": "default"}]},
        provider_config={"uri": "qemu:///system", **provider_config},
        workdir=str(tmp_path))


def _template(tmp_path: Path, **provider_config) -> CloudInitTemplate:
    return CloudInitTemplate(
        template_name="ubuntu-template",
        image_path=str(tmp_path / "base.qcow2"),
        workdir=str(tmp_path / "workdir"),
        provider_config={"uri": "qemu:///system", **provider_config})


class TestVirtInstallWrittenByItsCaller:
    """Two callers write virt-install's line themselves, and so its
    ``sudo``: a VM installed with no template, and a template's own install.
    Both took it from ``use_sudo`` alone."""

    CASES = [
        ({"use_sudo": False, "force_sudo_commands": ["virt-install"]}, True),
        ({"use_sudo": True, "sudo_skip_commands": ["virt-install"]}, False),
        ({"use_sudo": True}, True),
        ({"use_sudo": False}, False),
        ({"use_sudo": False, "force_sudo_commands": ["virt-install"],
          "sudo_skip_commands": ["virt-install"]}, True),
    ]
    IDS = ["forced", "skipped", "use_sudo", "no-sudo", "force-beats-skip"]

    @pytest.mark.parametrize("provider_config, sudo", CASES, ids=IDS)
    def test_a_vm_installed_with_no_template(
            self, fake_shell, tmp_path, provider_config, sudo):
        fake_shell.on("qemu-img", "create")
        fake_shell.on("virt-install")
        assert _bare_vm(tmp_path, **provider_config).create() is True
        install = fake_shell.ran("virt-install")
        assert install.sudo is sudo
        assert install.command.startswith(
            ("sudo " if sudo else "") + "virt-install --connect=qemu:///system ")

    @pytest.mark.parametrize("provider_config, sudo", CASES, ids=IDS)
    def test_the_install_of_a_template(
            self, fake_shell, tmp_path, provider_config, sudo):
        # it fails, so that nothing after it is run
        fake_shell.on("virt-install", code=1, stderr="no kvm here")
        template = _template(tmp_path, **provider_config)
        assert template._install_template(
            "/d/template.qcow2", "/d/seed.iso", None) is False
        (install,) = fake_shell.calls
        assert install.sudo is sudo
        assert install.command.startswith(
            ("sudo " if sudo else "") + "virt-install --connect=qemu:///system ")

    def test_what_the_caller_asks_is_what_build_command_decides(self):
        for provider_config, sudo in self.CASES:
            tool = VirtInstallCommand(provider_config)
            assert tool.tool_needs_sudo() is sudo
            assert tool.build_command().startswith("sudo ") is sudo


class TestTheBaseFollowsTheSameOrder:
    """A command made by the base goes by its first word."""

    def test_rm_takes_no_sudo_unless_forced(self):
        assert LibVirtCommandBase(provider_config={"use_sudo": True}) \
            .build_command("rm", "-f", "/d/x") == "rm -f /d/x"
        assert LibVirtCommandBase(provider_config={
            "use_sudo": True, "sudo_skip_commands": ["rm"],
            "force_sudo_commands": ["rm"]}) \
            .build_command("rm", "-f", "/d/x") == "sudo rm -f /d/x"

    def test_its_tool_is_named_by_its_path(self):
        tool = LibVirtCommandBase(provider_config={
            "use_sudo": True, "sudo_skip_commands": ["qemu-img"]})
        tool.command_path = "/usr/bin/qemu-img"
        assert tool.build_command("info", "/d/a.qcow2") \
            == "/usr/bin/qemu-img info /d/a.qcow2"
        assert tool.tool_needs_sudo() is False

    def test_nothing_to_run_is_decided_by_use_sudo(self):
        assert LibVirtCommandBase(provider_config={"use_sudo": True}) \
            .build_command() == "sudo"
        assert LibVirtCommandBase().build_command() == ""
        assert LibVirtCommandBase().tool_needs_sudo() is False
