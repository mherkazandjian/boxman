"""
The identity pass of a clone, when virt-sysprep may not open the clone's disk.

With ``qemu:///system`` libvirtd creates a clone's disk for root alone. Under
``use_sudo: false`` virt-sysprep runs as the user, who has libvirt (the
``libvirt`` group) and not that file, and every clone's pass ends with
libguestfs' ``Permission denied``. Under the ``auto`` policies the clone then
booted with its template's hostname, host keys and machine id, and the cause
read as one more failed pass: nothing named the disk, the user, or the fix.
``STDERR`` is what virt-sysprep printed on such a host.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import make_bare_manager

from boxman import guest_identity
from boxman.exceptions import (
    CloneSanitizerError,
    CloneSanitizerUnavailableError,
)
from boxman.guest_identity import CloneDegradation
from boxman.providers.libvirt import clone_vm
from boxman.providers.libvirt.clone_vm import (
    UNREADABLE_DISK_REASON,
    CloneVM,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("private_tempdir")]

DISK = ("/home/admin/workspaces/boxmandev/dc-provider-staging/staging/"
        "bprj__dc_provider_staging__bprj_staging_stage01.qcow2")

STDERR = (
    f"virt-sysprep: error: libguestfs error: {DISK}: Permission denied\n"
    "\n"
    "If reporting bugs, run virt-sysprep with debugging enabled and "
    "include the complete output:\n"
    "\n"
    "  virt-sysprep -v -x [...]\n")

MESSAGE = (
    "virt-sysprep, run as admin without sudo, cannot open the disk of vm "
    f"vm01: {DISK}: Permission denied. libvirtd creates a clone's disk for "
    "root alone, and access to libvirt (the libvirt group) is not access to "
    "that file. Set provider.libvirt.use_sudo to true, or add virt-sysprep "
    "to provider.libvirt.force_sudo_commands, with passwordless sudo for "
    "virt-sysprep for admin; then retry.")


@pytest.fixture(autouse=True)
def as_admin(monkeypatch):
    """boxman runs as the user ``admin``, uid 1000, whoever runs the tests."""
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr(clone_vm.pwd, "getpwuid",
                        lambda uid: SimpleNamespace(pw_name="admin"))


def _clone(tmp_path: Path, **provider_config) -> CloneVM:
    clone = CloneVM(
        src_vm_name="template-base", new_vm_name="vm01", info={},
        workdir=str(tmp_path), provider_config=provider_config)
    # the machine id alone: nothing is staged, so the pass is one command
    clone.ssh_host_keys_policy = "off"
    clone.hostname_policy = "off"
    return clone


def _failure(fake_shell, clone: CloneVM, stderr: str = STDERR,
             stdout: str = "") -> CloneSanitizerError:
    """What the pass raises when virt-sysprep ends with *stderr*."""
    fake_shell.on("timeout", stdout=stdout, stderr=stderr, code=1)
    with pytest.raises(CloneSanitizerError) as failed:
        clone.run_identity_pass(clone.build_identity_plan())
    (call,) = fake_shell.calls
    assert "virt-sysprep --domain=vm01" in call.command
    return failed.value


class TestADiskThePassMayNotOpen:

    def test_is_named_with_the_user_and_the_fix(self, fake_shell, tmp_path):
        error = _failure(fake_shell, _clone(tmp_path, use_sudo=False))
        assert isinstance(error, CloneSanitizerUnavailableError)
        assert str(error) == MESSAGE

    def test_so_is_one_virt_sysprep_reports_on_stdout(self, fake_shell, tmp_path):
        error = _failure(fake_shell, _clone(tmp_path), stderr="", stdout=STDERR)
        assert str(error) == MESSAGE

    def test_a_path_with_a_colon_and_a_space_is_named_whole(
            self, fake_shell, tmp_path):
        disk = "/srv/lab: two/vm 01.qcow2"
        error = _failure(
            fake_shell, _clone(tmp_path),
            stderr=f"virt-sysprep: error: libguestfs error: {disk}: "
                   "Permission denied\n")
        assert f"vm vm01: {disk}: Permission denied. " in str(error)

    def test_a_user_with_no_name_is_named_by_uid(
            self, fake_shell, tmp_path, monkeypatch):
        def no_entry(uid):
            raise KeyError(uid)
        monkeypatch.setattr(clone_vm.pwd, "getpwuid", no_entry)
        error = _failure(fake_shell, _clone(tmp_path))
        assert "run as uid 1000 without sudo" in str(error)
        assert "sudo for virt-sysprep for uid 1000; then retry." in str(error)


class TestItIsNotSaidOfAnotherFailure:
    """It is the general failure, with virt-sysprep's own words, as it was."""

    GENERAL = f"virt-sysprep identity pass failed for vm vm01: {STDERR.strip()}"

    def _general(self, error: CloneSanitizerError, detail: str | None = None):
        assert not isinstance(error, CloneSanitizerUnavailableError)
        assert str(error) == (
            self.GENERAL if detail is None else
            f"virt-sysprep identity pass failed for vm vm01: {detail}")

    @pytest.mark.parametrize("provider_config", [
        {"use_sudo": True},
        {"use_sudo": False, "force_sudo_commands": ["virt-sysprep"]},
    ], ids=["use_sudo", "the-force-list"])
    def test_when_the_pass_ran_under_sudo(
            self, fake_shell, tmp_path, provider_config):
        """root was refused: the cause is another, and so is the fix."""
        error = _failure(fake_shell, _clone(tmp_path, **provider_config))
        assert "sudo -n virt-sysprep" in fake_shell.commands[0]
        self._general(error)

    def test_when_boxman_is_root(self, fake_shell, tmp_path, monkeypatch):
        monkeypatch.setattr("os.geteuid", lambda: 0)
        self._general(_failure(fake_shell, _clone(tmp_path)))

    def test_inside_the_docker_runtime_where_it_runs_as_root(
            self, fake_shell, tmp_path):
        clone = _clone(tmp_path, runtime="docker-compose",
                       runtime_container="boxman-libvirt")
        self._general(_failure(fake_shell, clone))

    @pytest.mark.parametrize("detail", [
        "virt-sysprep: error: libguestfs error: could not create appliance "
        "through libvirt.",
        "virt-sysprep: error: no operating systems were found in the guest "
        "image",
        "bash: /usr/bin/virt-sysprep: Permission denied",
    ])
    def test_when_it_is_not_libguestfs_refused_a_disk(
            self, fake_shell, tmp_path, detail):
        self._general(_failure(fake_shell, _clone(tmp_path), stderr=detail),
                      detail)

    def test_the_skip_list_is_no_sudo(self, fake_shell, tmp_path):
        """``use_sudo: true`` with virt-sysprep skipped ran it as the user."""
        error = _failure(fake_shell, _clone(
            tmp_path, use_sudo=True, sudo_skip_commands=["virt-sysprep"]))
        assert str(error) == MESSAGE


class TestUnderAuto:
    """The clone goes on, and both the warning and the summary say why."""

    def _degraded(self, fake_shell, tmp_path) -> CloneDegradation:
        fake_shell.on("timeout", stderr=STDERR, code=1)
        clone = _clone(tmp_path, use_sudo=False)
        clone.info[guest_identity.CLONE_DEGRADATIONS_KEY] = []
        clone.apply_identity_policies()
        (record,) = clone.info[guest_identity.CLONE_DEGRADATIONS_KEY]
        return record

    def test_the_warning_carries_the_whole_cause(self, fake_shell, tmp_path):
        record = self._degraded(fake_shell, tmp_path)
        assert record.message == (
            "could not complete the offline identity pass for vm vm01; "
            "continuing because clone_machine_id=auto. The guest may have "
            "kept its template's machine id. Set the policy to required to "
            f"fail closed. Cause: {MESSAGE}")

    def test_the_summary_line_does_not_send_the_reader_after_the_tool(
            self, fake_shell, tmp_path):
        record = self._degraded(fake_shell, tmp_path)
        assert record.reason == UNREADABLE_DISK_REASON
        assert record.summary_line() == (
            "vm01: may have kept its template's machine id -- virt-sysprep "
            "cannot open the clone's disk without sudo "
            "(clone_machine_id=auto)")

    def test_a_tool_that_is_missing_is_still_called_that(
            self, fake_shell, tmp_path):
        fake_shell.on("timeout", stderr="virt-sysprep: not found", code=127)
        clone = _clone(tmp_path)
        clone.info[guest_identity.CLONE_DEGRADATIONS_KEY] = []
        clone.apply_identity_policies()
        (record,) = clone.info[guest_identity.CLONE_DEGRADATIONS_KEY]
        assert record.reason == (
            "a required host tool is missing or not permitted")

    def test_under_required_the_clone_is_refused_with_it(
            self, fake_shell, tmp_path, monkeypatch):
        fake_shell.on("timeout", stderr=STDERR, code=1)
        clone = _clone(tmp_path, use_sudo=False)
        clone.machine_id_policy = "required"
        discarded = []
        monkeypatch.setattr(clone, "discard_unsafe_clone", discarded.append)
        with pytest.raises(CloneSanitizerUnavailableError) as refused:
            clone.apply_identity_policies()
        assert str(refused.value) == MESSAGE
        assert discarded == [refused.value]


class TestTheClosingSummary:

    def test_its_last_line_fits_every_cause(self):
        """It said "install/repair virt-sysprep", which is not what a disk
        the user cannot read, or a sudo rule, asks for."""
        manager = make_bare_manager()
        manager.collect_clone_degradations({"vm01": [CloneDegradation(
            vm="vm01", properties=("machine id",),
            policies=("clone_machine_id=auto",),
            reason=UNREADABLE_DISK_REASON, cause=MESSAGE, message="")]})
        manager.report_clone_degradations()
        said = [call.args[0] for call in manager.logger.warning.call_args_list]
        assert said == [
            "1 VM(s) may have kept identity from their template; the "
            "offline identity pass did not complete:",
            "  vm01: may have kept its template's machine id -- virt-sysprep "
            "cannot open the clone's disk without sudo "
            "(clone_machine_id=auto)",
            "set the matching clone_* policy to 'required' to fail the clone "
            "instead of inheriting, or fix what stopped virt-sysprep on the "
            "hypervisor; the cause of each is logged beside its clone above.",
        ]


class TestASudoThatAsksForAPassword:
    """Its advice was to set ``use_sudo`` to false "when the active user
    already has libvirt access": the setup above, which fails."""

    DENIED = ("sudo: a terminal is required to read the password\n"
              "sudo: a password is required")

    def test_the_advice_is_passwordless_sudo(self, fake_shell, tmp_path):
        error = _failure(fake_shell, _clone(tmp_path, use_sudo=True),
                         stderr=self.DENIED)
        assert isinstance(error, CloneSanitizerUnavailableError)
        assert str(error) == (
            "virt-sysprep cannot run non-interactively with the configured "
            "sudo policy. Grant passwordless sudo for virt-sysprep, then "
            "retry. Running it without sudo (provider.libvirt.use_sudo: "
            "false, and virt-sysprep not in force_sudo_commands) is an "
            "answer only where the active user can read and write the "
            "clones' disks: libvirtd creates them for root alone, and "
            "access to libvirt is not access to those files.")

    def test_it_no_longer_offers_use_sudo_false_for_libvirt_access(
            self, fake_shell, tmp_path):
        error = _failure(fake_shell, _clone(tmp_path, use_sudo=True),
                         stderr=self.DENIED)
        assert "already has libvirt access" not in str(error)
        assert "or set provider.libvirt.use_sudo to false" not in str(error)
