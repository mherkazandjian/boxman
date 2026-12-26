"""
Unit tests for boxman.providers.libvirt.cloudinit.CloudInitTemplate.

Focus: image-path resolution, password hashing, VM-exists probe,
nocloud directory layout, and the build_seed_iso tool fallback chain.

The larger create_template / verify_and_shutdown flows are not covered
at unit level — they are orchestration and belong to integration tests.

Part of Phase 1.2 of the review plan
(see /home/mher/.claude/plans/check-the-claude-dir-fizzy-hearth.md).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from boxman.exceptions import TemplateError
from boxman.image_cache import ImageCache
from boxman.providers.libvirt import cloudinit as cloudinit_module
from boxman.providers.libvirt.cloudinit import (
    DEFAULT_DONE_MARKER,
    DEFAULT_META_DATA,
    DEFAULT_USER_DATA,
    CloudInitTemplate,
)
from boxman.utils.shell import ENGLISH
from conftest import _result
from fakes.shell import Answer, FakeShell
from fakes.shell_doubles import shell_answering

pytestmark = pytest.mark.unit


def _make_template(tmp_path: Path, **overrides) -> CloudInitTemplate:
    defaults = dict(
        template_name="ubuntu-template",
        image_path=str(tmp_path / "base.qcow2"),
        workdir=str(tmp_path / "workdir"),
        provider_config={"use_sudo": False, "uri": "qemu:///system"},
    )
    defaults.update(overrides)
    return CloudInitTemplate(**defaults)


class TestResolveImagePath:

    def test_strips_file_scheme(self):
        assert CloudInitTemplate._resolve_image_path("file:///var/img.qcow2") == "/var/img.qcow2"

    def test_leaves_http_unchanged(self):
        url = "http://example.com/img.qcow2"
        assert CloudInitTemplate._resolve_image_path(url) == url

    def test_leaves_https_unchanged(self):
        url = "https://example.com/img.qcow2"
        assert CloudInitTemplate._resolve_image_path(url) == url

    def test_expands_tilde(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/testuser")
        out = CloudInitTemplate._resolve_image_path("~/images/base.qcow2")
        assert out == "/home/testuser/images/base.qcow2"


class TestHashPassword:

    def test_returns_sha512_crypt(self):
        h = CloudInitTemplate.hash_password("hunter2")
        # SHA-512 crypt hashes start with $6$
        assert h.startswith("$6$")
        assert "hunter2" not in h

    def test_same_password_different_salts(self):
        # salt is random → two hashes of the same password must differ
        h1 = CloudInitTemplate.hash_password("same")
        h2 = CloudInitTemplate.hash_password("same")
        assert h1 != h2


class TestCheckVmExists:

    def test_true_when_name_in_list(self, tmp_path: Path):
        t = _make_template(tmp_path)
        with patch.object(t.virsh, "execute",
                          return_value=_result(stdout="other\nubuntu-template\n")):
            assert t._check_vm_exists() is True

    def test_false_when_absent(self, tmp_path: Path):
        t = _make_template(tmp_path)
        with patch.object(t.virsh, "execute",
                          return_value=_result(stdout="other\n")):
            assert t._check_vm_exists() is False

    def test_false_on_exec_failure(self, tmp_path: Path):
        t = _make_template(tmp_path)
        with patch.object(t.virsh, "execute", return_value=_result(ok=False)):
            assert t._check_vm_exists() is False


class TestPrepareNocloudDir:

    def test_creates_nocloud_dir_with_default_user_data(self, tmp_path: Path):
        t = _make_template(tmp_path)
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        assert Path(nocloud).is_dir()
        user_data = Path(nocloud) / "user-data"
        meta_data = Path(nocloud) / "meta-data"
        assert user_data.exists()
        assert meta_data.exists()
        assert user_data.read_text().startswith("#cloud-config")

    def test_meta_data_contains_template_name(self, tmp_path: Path):
        t = _make_template(tmp_path, template_name="custom-vm")
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        text = (Path(nocloud) / "meta-data").read_text()
        assert "instance-id: custom-vm-001" in text
        assert "local-hostname: custom-vm" in text

    def test_disabled_network_config_skipped(self, tmp_path: Path):
        t = _make_template(
            tmp_path, cloudinit_network_config="disabled",
        )
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        assert not (Path(nocloud) / "network-config").exists()

    def test_custom_network_config_written(self, tmp_path: Path):
        custom = "version: 2\nethernets:\n  eno1:\n    dhcp4: true\n"
        t = _make_template(tmp_path, cloudinit_network_config=custom)
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        assert (Path(nocloud) / "network-config").read_text() == custom

    def test_env_var_placeholder_expanded(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("CI_PASSWORD", "s3cret")
        ud = "#cloud-config\npassword: ${env:CI_PASSWORD}\n"
        t = _make_template(tmp_path, cloudinit_userdata=ud)
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        rendered = (Path(nocloud) / "user-data").read_text()
        assert "password: s3cret" in rendered
        assert "${env:" not in rendered

    def test_hash_placeholder_replaced_with_crypt_hash(self, tmp_path: Path):
        ud = "#cloud-config\npassword: ${hash:hunter2}\n"
        t = _make_template(tmp_path, cloudinit_userdata=ud)
        nocloud = t.prepare_nocloud_dir(str(tmp_path))
        rendered = (Path(nocloud) / "user-data").read_text()
        # Raw password must not appear in the output
        assert "hunter2" not in rendered
        # SHA-512 crypt hash quoted for YAML safety
        assert "password: '$6$" in rendered


    def test_a_seed_file_it_cannot_open_for_writing_is_replaced(
            self, tmp_path: Path):
        """#238: an earlier build under another user (root, or the docker
        runtime) leaves ``root:root 0644`` seed files in the user's own
        ``nocloud/``. They cannot be opened for writing, but the directory
        lets them be replaced. A 0444 file of our own refuses the same way."""
        if os.geteuid() == 0:
            pytest.skip("root opens any file for writing")
        nocloud = tmp_path / "nocloud"
        nocloud.mkdir()
        for name in ("user-data", "meta-data", "network-config"):
            (nocloud / name).write_text("stale\n")
            (nocloud / name).chmod(0o444)
        t = _make_template(tmp_path)
        t.prepare_nocloud_dir(str(tmp_path))
        assert (nocloud / "user-data").read_text().startswith("#cloud-config")
        assert "instance-id:" in (nocloud / "meta-data").read_text()
        assert (nocloud / "network-config").read_text() != "stale\n"

    def test_a_symlink_in_place_of_a_seed_file_is_not_written_through(
            self, tmp_path: Path):
        """The user-data carries password hashes; writing it through a
        symlink planted in ``nocloud/`` would put them wherever it points."""
        nocloud = tmp_path / "nocloud"
        nocloud.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_text("keep me\n")
        (nocloud / "user-data").symlink_to(elsewhere)
        t = _make_template(tmp_path)
        t.prepare_nocloud_dir(str(tmp_path))
        assert elsewhere.read_text() == "keep me\n"
        assert not (nocloud / "user-data").is_symlink()
        assert (nocloud / "user-data").read_text().startswith("#cloud-config")

    def test_what_appears_after_the_old_file_is_cleared_is_not_written(
            self, tmp_path: Path):
        """The file is created exclusively: a symlink planted between the
        unlink and the write makes it fail, not write through."""
        import boxman.providers.libvirt.cloudinit as cloudinit
        nocloud = tmp_path / "nocloud"
        nocloud.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_text("keep me\n")
        real_unlink = os.unlink

        def unlink_then_plant(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if path.endswith("user-data"):
                os.symlink(elsewhere, path)

        (nocloud / "user-data").write_text("stale\n")
        t = _make_template(tmp_path)
        with patch.object(cloudinit.os, "unlink", side_effect=unlink_then_plant), \
                pytest.raises(FileExistsError):
            t.prepare_nocloud_dir(str(tmp_path))
        assert elsewhere.read_text() == "keep me\n"


class TestBuildSeedIso:

    def test_cloud_localds_success_returns_true(self, tmp_path: Path):
        t = _make_template(tmp_path)
        (tmp_path / "nocloud").mkdir()
        with patch.object(t.virsh, "execute_shell",
                          return_value=_result(ok=True)) as shell:
            ok = t.build_seed_iso(str(tmp_path / "nocloud"), str(tmp_path / "seed.iso"))
        assert ok is True
        shell.assert_called_once()
        assert "cloud-localds" in shell.call_args.args[0]

    def test_falls_back_to_genisoimage(self, tmp_path: Path):
        t = _make_template(tmp_path)
        (tmp_path / "nocloud").mkdir()
        calls = []

        def fake(cmd, *_a, **_kw):
            calls.append(cmd)
            # only genisoimage succeeds; cloud-localds fails
            return _result(ok=("genisoimage" in cmd))

        with patch.object(t.virsh, "execute_shell", side_effect=fake):
            ok = t.build_seed_iso(str(tmp_path / "nocloud"), str(tmp_path / "seed.iso"))
        assert ok is True
        assert any("cloud-localds" in c for c in calls)
        assert any("genisoimage" in c for c in calls)

    def test_all_tools_fail_returns_false(self, tmp_path: Path):
        t = _make_template(tmp_path)
        (tmp_path / "nocloud").mkdir()
        with patch.object(t.virsh, "execute_shell",
                          return_value=_result(ok=False, stderr="nope")):
            ok = t.build_seed_iso(str(tmp_path / "nocloud"), str(tmp_path / "seed.iso"))
        assert ok is False

    def test_includes_network_config_flag_when_present(self, tmp_path: Path):
        t = _make_template(tmp_path)
        nocloud = tmp_path / "nocloud"
        nocloud.mkdir()
        (nocloud / "network-config").write_text("version: 2\n")
        with patch.object(t.virsh, "execute_shell",
                          return_value=_result(ok=True)) as shell:
            t.build_seed_iso(str(nocloud), str(tmp_path / "seed.iso"))
        cmd = shell.call_args.args[0]
        assert "--network-config=" in cmd


class TestDefaultTemplates:

    def test_default_user_data_is_cloud_config(self):
        rendered = DEFAULT_USER_DATA.format(hostname="demo")
        assert rendered.startswith("#cloud-config")
        assert "hostname: demo" in rendered

    def test_default_meta_data_contains_placeholders(self):
        rendered = DEFAULT_META_DATA.format(instance_id="abc", hostname="demo")
        assert "instance-id: abc" in rendered
        assert "local-hostname: demo" in rendered


class TestCloudinitTimeouts:
    """The cloud-init verification caps are per-template knobs (conf.yml)."""

    SLEEP = "boxman.providers.libvirt.cloudinit.time.sleep"

    def test_defaults_match_previous_hardcoded_values(self, tmp_path: Path):
        t = _make_template(tmp_path)
        assert t.cloudinit_agent_timeout == 300
        assert t.cloudinit_guest_exec_timeout == 120
        assert t.cloudinit_done_timeout == 120
        assert t.cloudinit_fallback_timeout == 180

    def test_overrides_are_stored(self, tmp_path: Path):
        t = _make_template(
            tmp_path,
            cloudinit_done_timeout=900,
            cloudinit_guest_exec_timeout=180,
        )
        assert t.cloudinit_done_timeout == 900
        assert t.cloudinit_guest_exec_timeout == 180

    def test_a_quoted_timeout_is_coerced(self, tmp_path: Path):
        # yaml hands back "900" for a quoted value; left alone it reaches the
        # // in the wait loops and raises TypeError, long after virt-install
        # has already booted the VM
        t = _make_template(tmp_path, cloudinit_done_timeout="900")
        assert t.cloudinit_done_timeout == 900

    @pytest.mark.parametrize("value", [None, "abc", "", -5, [300]])
    def test_a_nonsense_timeout_is_rejected_up_front(self, tmp_path: Path, value):
        with pytest.raises(ValueError, match="cloudinit_done_timeout"):
            _make_template(tmp_path, cloudinit_done_timeout=value)

    def test_zero_means_skip_the_wait(self, tmp_path: Path):
        t = _make_template(tmp_path, cloudinit_fallback_timeout=0)
        assert t.cloudinit_fallback_timeout == 0

    def test_poll_done_marker_honours_configured_timeout(self, tmp_path: Path):
        t = _make_template(tmp_path, cloudinit_done_timeout=7)
        with patch.object(t.virsh, "execute", return_value=_result(ok=False)), \
                patch(self.SLEEP) as sleep:
            assert t._poll_done_marker("/var/log/done") is False
        # back-off 1 + 2 + 4 == the 7s cap
        assert sum(c.args[0] for c in sleep.call_args_list) == 7

    def test_explicit_max_wait_still_wins(self, tmp_path: Path):
        t = _make_template(tmp_path, cloudinit_done_timeout=900)
        with patch.object(t.virsh, "execute", return_value=_result(ok=False)), \
                patch(self.SLEEP) as sleep:
            assert t._poll_done_marker("/var/log/done", max_wait=3) is False
        assert sum(c.args[0] for c in sleep.call_args_list) == 3

    def test_fallback_wait_honours_configured_timeout(self, tmp_path: Path):
        t = _make_template(tmp_path, cloudinit_fallback_timeout=30)
        with patch.object(t.virsh, "execute", return_value=_result(ok=True)), \
                patch(self.SLEEP) as sleep:
            t._wait_cloudinit_fallback()
        assert sleep.call_count == 3          # range(0, 30, 10)

    def test_agent_wait_loop_scales_with_timeout(self, tmp_path: Path):
        # agent never answers: 10s cap / 2s per probe == 5 guest-ping attempts,
        # then a zero-length blind wait, then the shutdown path. Blind only
        # without a done marker: one of its own user-data has none
        t = _make_template(
            tmp_path, cloudinit_agent_timeout=10, cloudinit_fallback_timeout=0,
            cloudinit_userdata="#cloud-config\n")
        pings = 0

        def fake_execute(*args, **kwargs):
            nonlocal pings
            if args and args[0] == "qemu-agent-command":
                pings += 1
                return _result(ok=False)
            return _result(stdout="shut off")

        with patch.object(t.virsh, "execute", side_effect=fake_execute), \
                patch(self.SLEEP):
            assert t.verify_and_shutdown() is True
        assert pings == 5

    def test_guest_exec_loop_scales_with_timeout(self, tmp_path: Path):
        # agent answers guest-ping but guest-exec stays blacklisted:
        # 1 ping + (20s / 5s) == 4 guest-exec probes, then the blind wait
        # of a template without a done marker
        t = _make_template(
            tmp_path, cloudinit_guest_exec_timeout=20,
            cloudinit_fallback_timeout=0, cloudinit_userdata="#cloud-config\n")
        exec_probes = 0

        def fake_execute(*args, **kwargs):
            nonlocal exec_probes
            if args and args[0] == "qemu-agent-command":
                payload = args[2]
                if "guest-exec" in payload:
                    exec_probes += 1
                    return _result(ok=False)
                return _result(ok=True)  # guest-ping
            return _result(stdout="shut off")

        with patch.object(t.virsh, "execute", side_effect=fake_execute), \
                patch(self.SLEEP):
            assert t.verify_and_shutdown() is True
        assert exec_probes == 4


class TestVerificationFailureLeavesCleanState:
    """
    What is left behind when cloud-init cannot be verified.

    A template VM left *running* is worse than a failed one: the next
    ``create-templates`` reports "already exists", and ``up`` sees the domain,
    skips creation and virt-clones a running guest.
    """

    SLEEP = "boxman.providers.libvirt.cloudinit.time.sleep"

    @staticmethod
    def _template(tmp_path: Path, **overrides):
        t = _make_template(tmp_path, cloudinit_userdata="#cloud-config\n",
                           cloudinit_done_marker="/var/log/done", **overrides)
        calls: list = []

        def fake_execute(*args, **kwargs):
            calls.append(args)
            # domstate is asked whether the VM went down
            if args and args[0] == "domstate":
                return _result(stdout="shut off")
            if args and args[0] == "qemu-agent-command":
                payload = args[2]
                # the agent answers, guest-exec works, the marker never appears
                return _result(ok=("guest-ping" in payload or "guest-exec" in payload),
                               stdout='{"return": {"pid": 1}}')
            return _result()

        t.virsh.execute = fake_execute
        return t, calls

    def test_a_missing_marker_still_shuts_the_vm_down(self, tmp_path: Path):
        t, calls = self._template(tmp_path, cloudinit_done_timeout=1)
        with patch(self.SLEEP), pytest.raises(TemplateError):
            t.verify_and_shutdown()
        assert any(args[0] == "shutdown" for args in calls), \
            "the template VM was left running"

    def test_no_marker_configured_is_not_a_hard_failure(self, tmp_path: Path):
        # nothing to check against is not the same as a failed check: falling
        # back to a blind wait keeps templates that predate the marker working
        t = _make_template(tmp_path, cloudinit_userdata="#cloud-config\n",
                           cloudinit_fallback_timeout=0)
        assert t.cloudinit_done_marker is None

        def fake_execute(*args, **kwargs):
            if args and args[0] == "qemu-agent-command":
                return _result(ok=True)
            return _result(stdout="shut off")

        t.virsh.execute = fake_execute
        with patch(self.SLEEP):
            assert t.verify_and_shutdown() is True

    def test_a_template_without_its_own_cloudinit_gets_the_default_marker(self, tmp_path: Path):
        # an implicit template synthesised from `base_image: oci://…` has
        # nowhere to declare one, but it runs DEFAULT_USER_DATA, whose last
        # runcmd entry appends to this file
        t = _make_template(tmp_path)
        assert t.cloudinit_done_marker == DEFAULT_DONE_MARKER

    def test_the_default_marker_is_written_last_not_early(self):
        # write_files runs in the config stage, before runcmd: a marker from
        # there would be found while the template was still being built
        from boxman.images.cloudinit_presets import DEFAULT_USER_DATA
        assert DEFAULT_DONE_MARKER not in DEFAULT_USER_DATA.split("runcmd:")[0]
        last_runcmd = DEFAULT_USER_DATA.rstrip().splitlines()[-1]
        assert DEFAULT_DONE_MARKER in last_runcmd, last_runcmd


class _Guest:
    """
    A template VM's guest agent, as boxman reaches it with ``virsh
    qemu-agent-command``, on a clock that moves only when boxman sleeps.

    The agent answers from *agent_at* seconds on, allows guest-exec from
    *exec_at* on (Rocky/RHEL agents refuse it until the box's runcmd
    restarts them), and the done marker is in the guest from *marker_at*
    on. None is never.
    """

    MARKER = "/var/log/done"

    def __init__(self) -> None:
        self.agent_at: int | None = 0
        self.exec_at: int | None = 0
        self.marker_at: int | None = 0
        self.now = 0
        self.scripts: dict[int, str] = {}
        #: (when, what the guest said) for each look for the marker
        self.looks: list[tuple[int, str]] = []

    def sleep(self, seconds) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return 5000.0 + self.now

    def _by(self, moment: int | None) -> bool:
        return moment is not None and self.now >= moment

    @property
    def seen(self) -> bool:
        """Whether boxman looked for the marker and the guest had it."""
        return any(said == "MARKER_FOUND" for _when, said in self.looks)

    def answer(self, call) -> Answer:
        payload = json.loads(call.argv[-1])
        if not self._by(self.agent_at):
            return Answer(code=1, stderr=(
                "error: Guest agent is not responding: QEMU guest agent is "
                "not connected"))
        command = payload["execute"]
        if command == "guest-ping":
            return Answer(stdout='{"return":{}}')
        if command == "guest-exec":
            if not self._by(self.exec_at):
                return Answer(code=1, stderr=(
                    "error: internal error: unable to execute QEMU agent "
                    "command 'guest-exec': Command guest-exec has been "
                    "disabled: the command is not allowed"))
            pid = len(self.scripts) + 1
            self.scripts[pid] = payload["arguments"]["arg"][-1]
            return Answer(stdout=json.dumps({"return": {"pid": pid}}))
        assert command == "guest-exec-status", payload
        script = self.scripts[payload["arguments"]["pid"]]
        out = ""
        if script.startswith(f"test -f {self.MARKER} "):
            out = ("MARKER_FOUND" if self._by(self.marker_at)
                   else "MARKER_MISSING")
            self.looks.append((self.now, out))
        return Answer(stdout=json.dumps({"return": {
            "exited": True, "exitcode": 0,
            "out-data": base64.b64encode(out.encode()).decode()}}))


@pytest.fixture
def guest(fake_shell):
    """A :class:`_Guest` that every ``virsh`` the wait runs is answered by,
    and whose clock is the one the wait reads and sleeps on."""
    fake = _Guest()
    fake_shell.on("virsh", "qemu-agent-command", does=fake.answer)
    fake_shell.on("virsh", "shutdown")
    fake_shell.on("virsh", "domstate", stdout="shut off\n")
    with patch.object(cloudinit_module.time, "sleep", fake.sleep), \
            patch.object(cloudinit_module.time, "monotonic", fake.monotonic):
        yield fake


class TestADoneMarkerIsAcceptedOnlyOnceSeen:
    """
    A template with a ``cloudinit_done_marker`` is accepted only once the
    marker has been seen in the guest.

    Where the guest could not be looked in -- the agent had not answered,
    or refused guest-exec, as Rocky/RHEL agents do until the box's runcmd
    restarts them -- boxman waited ``cloudinit_fallback_timeout`` blind and
    reported the template created. On 2026-12-12 a Rocky 9 template was
    shut down that way in the middle of its ``dnf update``: SELinux still
    enforcing, no ``/admin/.ssh``, and every clone refused ssh.
    """

    @staticmethod
    def _template(tmp_path: Path, **overrides) -> CloudInitTemplate:
        return _make_template(
            tmp_path, cloudinit_userdata="#cloud-config\n",
            cloudinit_done_marker=_Guest.MARKER, **overrides)

    def test_guest_exec_refused_for_the_whole_wait_fails_the_template(
            self, tmp_path: Path, guest, fake_shell):
        guest.exec_at = None    # the runcmd that allows it never ran
        t = self._template(tmp_path)
        with pytest.raises(TemplateError) as failed:
            t.verify_and_shutdown()

        message = str(failed.value)
        assert "\n" not in message
        assert f"done marker {_Guest.MARKER} was not seen" in message
        assert "the guest agent still refused guest-exec" in message
        assert "raise cloudinit_done_timeout (now 120s)" in message
        waited = int(re.search(r"not seen in (\d+)s", message).group(1))
        # the guest-exec wait, then at least as long as the blind wait was
        assert waited == guest.now >= 120 + 180
        assert fake_shell.runs("virsh", "shutdown"), "left running"

    def test_guest_exec_allowed_after_its_wait_is_still_waited_for(
            self, tmp_path: Path, guest):
        # a long package update: runcmd allows guest-exec at 250s, after
        # the 120s guest-exec wait, and writes the marker at 260s
        guest.exec_at, guest.marker_at = 250, 260
        t = self._template(tmp_path)
        assert t.verify_and_shutdown() is True
        assert guest.seen
        # taken when it was there, not after a blind wait of its own
        assert guest.now < 120 + 180

    def test_an_agent_that_never_answers_fails_the_template(
            self, tmp_path: Path, guest):
        guest.agent_at = None
        t = self._template(tmp_path, cloudinit_agent_timeout=10)
        with pytest.raises(TemplateError,
                           match="the guest agent did not answer"):
            t.verify_and_shutdown()

    def test_an_agent_that_answers_late_is_still_waited_for(
            self, tmp_path: Path, guest):
        # an agent the box installs from its own package list starts late:
        # after the 300s agent wait
        guest.agent_at, guest.marker_at = 320, 330
        t = self._template(tmp_path)
        assert t.verify_and_shutdown() is True
        assert guest.seen

    @pytest.mark.parametrize("done, fallback", [(120, 600), (900, 180)],
                             ids=["fallback-is-longer", "done-is-longer"])
    def test_the_poll_is_as_long_as_the_longer_of_the_two_waits(
            self, tmp_path: Path, guest, done: int, fallback: int):
        # what the blind wait gave cloud-init is never taken away, and a
        # raised cloudinit_done_timeout is what the message asks for
        window = max(done, fallback)
        guest.exec_at = 120 + window - 40
        guest.marker_at = guest.exec_at + 10
        t = self._template(tmp_path, cloudinit_done_timeout=done,
                           cloudinit_fallback_timeout=fallback)
        assert t.verify_and_shutdown() is True
        assert guest.seen

    def test_a_marker_that_never_appears_says_the_file_was_not_there(
            self, tmp_path: Path, guest):
        guest.marker_at = None
        t = self._template(tmp_path)
        with pytest.raises(TemplateError,
                           match="guest-exec worked, and the file was not "
                                 "there; raise cloudinit_done_timeout"):
            t.verify_and_shutdown()

    def test_without_a_marker_a_refused_guest_exec_still_waits_blind(
            self, tmp_path: Path, guest):
        # nothing to look for: today's blind wait, and success after it
        guest.exec_at = None
        t = _make_template(tmp_path, cloudinit_userdata="#cloud-config\n")
        assert t.cloudinit_done_marker is None
        assert t.verify_and_shutdown() is True
        assert guest.looks == []
        assert guest.now == 120 + 180


class TestATemplateWhoseMarkerWasNotSeen:
    """
    What is left of a template whose cloud-init was not seen to finish.

    Its domain is undefined: ``up``, ``provision`` and ``update`` take a
    defined template domain as built, skip building it and clone it -- the
    ssh refusals of 2026-12-12 came from such a clone. Its disk is kept for
    inspection, and the next build replaces it.
    """

    @staticmethod
    def _template(tmp_path: Path, fake_shell, replacing: bool):
        t = _make_template(tmp_path)
        TestCreateTemplateSafeguards._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=replacing)
        t.verify_and_shutdown.side_effect = TemplateError(
            "the cloud-init done marker /var/log/done was not seen in 311s")
        fake_shell.on("virt-install")
        fake_shell.on("virsh", "undefine")
        return t

    def test_its_domain_is_undefined_and_its_disk_kept(
            self, tmp_path: Path, fake_shell, captured_logs):
        t = self._template(tmp_path, fake_shell, replacing=False)
        with pytest.raises(TemplateError) as failed:
            t.create_template()

        undefine = fake_shell.ran("virsh", "undefine")
        assert undefine.argv[-1] == t.template_name
        assert "--remove-all-storage" not in undefine.argv
        disk = os.path.join(t.workdir, t.template_name,
                            f"{t.template_name}.qcow2")
        assert Path(disk).read_bytes() == b"disk"
        assert f"disk is kept for inspection at {disk}" in str(failed.value)
        assert failed.value.__cause__ is t.verify_and_shutdown.side_effect
        messages = " ".join(r.getMessage() for r in captured_logs.records)
        assert "created successfully" not in messages

    def test_one_that_replaced_the_old_template_says_none_is_defined(
            self, tmp_path: Path, fake_shell, captured_logs):
        t = self._template(tmp_path, fake_shell, replacing=True)
        fake_shell.on("virsh", "destroy")
        fake_shell.on("virsh", "domstate", stdout="shut off\n")
        fake_shell.on("virsh", "list", stdout="")
        with pytest.raises(TemplateError):
            t.create_template(force=True)

        assert [call.argv[-1] for call in fake_shell.runs("virsh", "undefine")
                ] == ["--remove-all-storage", t.template_name]
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "was removed before this step" in errors
        assert "no replacement is defined" in errors


class TestAgentCommand:
    """
    Guest-agent calls must go through VirshCommand (#85 item 5).

    A raw ``virsh qemu-agent-command …`` shell string ignores the configured
    ``uri`` (e.g. qemu+ssh://…) and the ``virsh_cmd`` override, so template
    creation with a non-default URI polled the wrong libvirt daemon.
    """

    def _run_capture(self, t: CloudInitTemplate, payload: str) -> str:
        with FakeShell() as shell:
            shell.on("virsh", "qemu-agent-command")
            t._agent_command(payload)
        return shell.ran("virsh").command

    def test_custom_uri_is_used(self, tmp_path: Path):
        t = _make_template(tmp_path, provider_config={
            "use_sudo": False,
            "uri": "qemu+ssh://root@example.com/system",
        })
        cmd = self._run_capture(t, '{"execute":"guest-ping"}')
        assert "-c qemu+ssh://root@example.com/system" in cmd

    def test_virsh_cmd_override_is_used(self, tmp_path: Path):
        t = _make_template(tmp_path, provider_config={
            "use_sudo": False,
            "virsh_cmd": "/usr/local/bin/virsh",
        })
        cmd = self._run_capture(t, '{"execute":"guest-ping"}')
        assert cmd.startswith(f"{ENGLISH} /usr/local/bin/virsh ")

    def test_sudo_is_applied(self, tmp_path: Path):
        t = _make_template(tmp_path, provider_config={"use_sudo": True})
        cmd = self._run_capture(t, '{"execute":"guest-ping"}')
        assert cmd.startswith(f"{ENGLISH} sudo virsh -c qemu:///system ")

    def test_payload_is_a_single_quoted_token(self, tmp_path: Path):
        t = _make_template(tmp_path)
        cmd = self._run_capture(t, '{"execute":"guest-ping"}')
        assert "qemu-agent-command ubuntu-template " in cmd
        assert cmd.endswith('\'{"execute":"guest-ping"}\'')

    def test_a_command_the_agent_does_not_answer_is_handed_back(
            self, tmp_path: Path):
        """Each caller reads it: a ping is tried again, a poll goes on."""
        t = _make_template(tmp_path)
        with FakeShell() as shell:
            shell.on("virsh", "qemu-agent-command", code=1,
                     stderr="error: Guest agent is not responding")
            answer = t._agent_command('{"execute":"guest-ping"}')
        assert (answer.ok, answer.stderr) == (
            False, "error: Guest agent is not responding")

    def test_verify_and_shutdown_routes_pings_through_virsh(self, tmp_path: Path):
        # the polling loop must call virsh.execute("qemu-agent-command", …),
        # not a raw shell string
        t = _make_template(
            tmp_path, cloudinit_agent_timeout=2, cloudinit_fallback_timeout=0,
            cloudinit_userdata="#cloud-config\n",  # no implicit done marker
        )
        with patch.object(t.virsh, "execute",
                          return_value=_result(stdout="shut off")) as ex, \
                patch("boxman.providers.libvirt.cloudinit.time.sleep"):
            assert t.verify_and_shutdown() is True
        assert ex.call_args_list[0].args[0] == "qemu-agent-command"


class TestCreateTemplateSafeguards:
    """
    Safeguards in create_template (#85 item 26):

    - ``--force`` must wait for the old domain to shut off before undefine,
      and must abort when undefine fails (otherwise the virt-install below
      dies with "domain already exists").
    - A libvirt network without DHCP must abort before virt-install instead
      of burning the full guest-agent timeout.
    """

    SLEEP = "boxman.providers.libvirt.cloudinit.time.sleep"

    @staticmethod
    def _stub_success_path(t: CloudInitTemplate) -> None:
        """Stub out everything past the VM-exists / DHCP gates. The disk and
        seed stubs write their files: the build moves them into place."""
        t._resolve_bridge = MagicMock(return_value="virbr0")
        t._verify_dhcp_on_network = MagicMock(return_value=True)
        t.copy_base_image = MagicMock(
            side_effect=lambda dst: Path(dst).write_bytes(b"disk") or True)
        t.prepare_nocloud_dir = MagicMock(return_value="/nocloud")
        t.build_seed_iso = MagicMock(
            side_effect=lambda _nocloud, iso: Path(iso).write_bytes(b"seed")
            or True)
        t.verify_and_shutdown = MagicMock(return_value=True)

    def test_force_recreate_waits_for_shut_off_before_undefine(self, tmp_path: Path):
        t = _make_template(tmp_path)
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=True)
        calls: list[str] = []
        states = iter(["running", "running", "shut off"])

        def fake_execute(cmd, *args, **kwargs):
            calls.append(cmd)
            if cmd == "domstate":
                return _result(stdout=next(states, "shut off"))
            return _result()

        with patch.object(t.virsh, "execute", side_effect=fake_execute), \
                patch(self.SLEEP), \
                shell_answering():
            assert t.create_template(force=True) is True
        assert calls.index("destroy") < calls.index("domstate") < calls.index("undefine")
        # two "running" polls + one "shut off" before undefine
        assert calls[:calls.index("undefine")].count("domstate") == 3

    def test_force_recreate_aborts_when_undefine_fails(self, tmp_path: Path):
        t = _make_template(tmp_path)
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=True)

        def fake_execute(cmd, *args, **kwargs):
            if cmd == "domstate":
                return _result(stdout="shut off")
            if cmd == "undefine":
                return _result(ok=False, stderr="domain is still active")
            return _result()

        with patch.object(t.virsh, "execute", side_effect=fake_execute), \
                patch(self.SLEEP), FakeShell() as shell:
            assert t.create_template(force=True) is False
        assert shell.calls == []   # no virt-install
        # what was built for the replacement is not left behind
        template_dir = Path(t.workdir) / t.template_name
        assert not list(template_dir.glob(f"*{t.STAGED_SUFFIX}"))

    def test_force_recreate_aborts_when_vm_stays_running(self, tmp_path: Path):
        t = _make_template(tmp_path)
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=True)
        calls: list[str] = []

        def fake_execute(cmd, *args, **kwargs):
            calls.append(cmd)
            if cmd == "domstate":
                return _result(stdout="running")
            return _result()

        with patch.object(t.virsh, "execute", side_effect=fake_execute), \
                patch(self.SLEEP):
            assert t.create_template(force=True) is False
        assert calls.count("domstate") == 30  # polled until the cap, then gave up
        assert "undefine" not in calls

    def test_create_template_aborts_when_dhcp_missing(self, tmp_path: Path):
        t = _make_template(tmp_path)
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=False)
        t._verify_dhcp_on_network = MagicMock(return_value=False)
        with patch.object(t.virsh, "execute", return_value=_result()):
            assert t.create_template() is False
        t.copy_base_image.assert_not_called()

    def test_the_template_is_installed_by_this_virt_install(
            self, tmp_path: Path):
        """The whole command: each word of it decides what the template VM
        is made of. It has two ``--disk`` options, the image and the seed
        as a CD-ROM, which is why it is not built from keywords."""
        t = _make_template(tmp_path)
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=False)
        with patch.object(t.virsh, "execute", return_value=_result()), \
                shell_answering("virt-install") as shell:
            assert t.create_template() is True

        there = Path(t.workdir) / "ubuntu-template"
        assert shell.ran("virt-install").argv == [
            "virt-install", "--connect=qemu:///system",
            "--name=ubuntu-template", "--memory=2048", "--vcpus=2",
            "--os-variant=generic", "--import",
            f"--disk=path={there / 'ubuntu-template.qcow2'},format=qcow2,"
            f"bus=virtio,discard=unmap",
            f"--disk=path={there / 'seed.iso'},device=cdrom",
            "--network=bridge=virbr0,model=virtio",
            "--graphics=vnc", "--video=virtio",
            "--channel=unix,target_type=virtio,name=org.qemu.guest_agent.0",
            "--noautoconsole"]

    def test_explicit_bridge_skips_the_dhcp_check(self, tmp_path: Path):
        t = _make_template(tmp_path, bridge="virbr0")
        self._stub_success_path(t)
        t._check_vm_exists = MagicMock(return_value=False)
        with patch.object(t.virsh, "execute", return_value=_result()), \
                shell_answering():
            assert t.create_template() is True
        t._verify_dhcp_on_network.assert_not_called()


class TestAForcedRebuildKeepsTheOldTemplateUntilItCanReplaceIt:
    """
    #238: ``--force`` destroyed and undefined the working template first,
    and only then ran the steps that can fail: the DHCP check, fetching the
    base image, resizing it, writing the cloud-init seed. A predictable
    error there left no template at all. The new disk and seed are now
    built under other names first, and the old template is removed only
    once they are ready.
    """

    SLEEP = "boxman.providers.libvirt.cloudinit.time.sleep"

    @staticmethod
    def _forced(tmp_path: Path, **overrides):
        """A template whose domain exists, with its old disk and seed on
        disk, and every external step stood in for."""
        t = _make_template(tmp_path, **overrides)
        template_dir = tmp_path / "workdir" / t.template_name
        template_dir.mkdir(parents=True)
        (template_dir / f"{t.template_name}.qcow2").write_bytes(b"old image")
        (template_dir / "seed.iso").write_bytes(b"old seed")
        events: list = []

        def copy(dst):
            events.append(("copy", dst))
            Path(dst).write_bytes(b"new image")
            return True

        def seed(nocloud_dir, iso):
            events.append(("seed", iso))
            Path(iso).write_bytes(b"new seed")
            return True

        def execute(cmd, *args, **kwargs):
            events.append((cmd, *args))
            if cmd == "domstate":
                return _result(stdout="shut off")
            if cmd == "list":
                # by default no domain of that name once the old is gone
                return (t.listings.pop(0) if len(t.listings) > 1
                        else t.listings[0])
            return _result()

        t.listings = [_result(stdout="")]
        t._check_vm_exists = MagicMock(return_value=True)
        t._resolve_bridge = MagicMock(return_value="virbr0")
        t._verify_dhcp_on_network = MagicMock(return_value=True)
        t.copy_base_image = MagicMock(side_effect=copy)
        t.build_seed_iso = MagicMock(side_effect=seed)
        t.verify_and_shutdown = MagicMock(return_value=True)
        t.virsh.execute = MagicMock(side_effect=execute)
        return t, template_dir, events

    @staticmethod
    def _files(template_dir: Path) -> list[str]:
        return sorted(p.name for p in template_dir.iterdir() if p.is_file())

    @staticmethod
    def _fail_dhcp(t, template_dir):
        t._verify_dhcp_on_network.return_value = False

    @staticmethod
    def _fail_copy(t, template_dir):
        def copy(dst):
            Path(dst).write_bytes(b"half an image")
            return False
        t.copy_base_image.side_effect = copy

    @staticmethod
    def _fail_resize(t, template_dir):
        t.disk_size = "20G"
        t._resize_disk_image = MagicMock(return_value=False)

    @staticmethod
    def _fail_nocloud(t, template_dir):
        if os.geteuid() == 0:
            pytest.skip("root writes through any permission")
        nocloud = template_dir / "nocloud"
        nocloud.mkdir()
        (nocloud / "user-data").write_text("stale\n")
        nocloud.chmod(0o555)   # nothing in it can be replaced

    @staticmethod
    def _fail_value(t, template_dir):
        # from the review: preparing the user-data can raise ValueError (a
        # password the hash backend refuses) once the disk is staged
        t.prepare_nocloud_dir = MagicMock(
            side_effect=ValueError("password too long"))

    @staticmethod
    def _fail_seed(t, template_dir):
        def seed(nocloud_dir, iso):
            Path(iso).write_bytes(b"half a seed")
            return False
        t.build_seed_iso.side_effect = seed

    @pytest.mark.parametrize("fail", [
        "_fail_dhcp", "_fail_copy", "_fail_resize", "_fail_nocloud",
        "_fail_value", "_fail_seed"])
    def test_a_step_that_fails_leaves_the_old_template_as_it_was(
            self, tmp_path: Path, fail: str, captured_logs):
        t, template_dir, events = self._forced(tmp_path)
        getattr(self, fail)(t, template_dir)
        try:
            with patch(self.SLEEP), \
                    FakeShell() as shell:
                assert t.create_template(force=True) is False
        finally:
            (template_dir / "nocloud").exists() and \
                (template_dir / "nocloud").chmod(0o755)

        commands = [e[0] for e in events]
        assert "destroy" not in commands and "undefine" not in commands
        assert shell.calls == []   # no virt-install
        assert (template_dir / f"{t.template_name}.qcow2").read_bytes() \
            == b"old image"
        assert (template_dir / "seed.iso").read_bytes() == b"old seed"
        # nothing half-built is left next to them
        assert self._files(template_dir) == sorted(
            [f"{t.template_name}.qcow2", "seed.iso"])
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "left as it was" in errors

    def test_the_old_template_goes_only_once_the_new_one_is_ready(
            self, tmp_path: Path, captured_logs):
        t, template_dir, events = self._forced(tmp_path)
        t.disk_size = "20G"
        t._resize_disk_image = MagicMock(return_value=True)
        disk = template_dir / f"{t.template_name}.qcow2"
        with patch(self.SLEEP), \
                shell_answering() as shell:
            assert t.create_template(force=True) is True

        order = [e[0] for e in events]
        assert order.index("copy") < order.index("destroy")
        assert order.index("seed") < order.index("destroy")
        # built under other names: --remove-all-storage takes what the old
        # domain names, which would otherwise be the new disk and seed
        staged_disk = next(e[1] for e in events if e[0] == "copy")
        staged_seed = next(e[1] for e in events if e[0] == "seed")
        assert staged_disk != str(disk)
        # the old disk is not resized in place either
        t._resize_disk_image.assert_called_once_with(staged_disk, "20G")
        assert staged_seed != str(template_dir / "seed.iso")
        assert disk.read_bytes() == b"new image"
        assert (template_dir / "seed.iso").read_bytes() == b"new seed"
        assert self._files(template_dir) == sorted(
            [disk.name, "seed.iso"])
        install = shell.commands[-1]
        assert f"--disk=path={disk}," in install
        assert f"--disk=path={template_dir / 'seed.iso'},device=cdrom" in install
        # a success claims neither outcome of a failure
        messages = " ".join(r.getMessage() for r in captured_logs.records)
        assert "left as it was" not in messages
        assert "was removed before" not in messages

    def test_staged_names_are_not_removed_once_moved_into_place(
            self, tmp_path: Path):
        """From round 2 of the review: after the swap this run owns nothing
        at the staged names, but its cleanup still unlinked them -- taking
        what another rebuild of the template staged there meanwhile."""
        t, template_dir, events = self._forced(tmp_path)
        others = [template_dir / f"{t.template_name}.qcow2{t.STAGED_SUFFIX}",
                  template_dir / f"seed.iso{t.STAGED_SUFFIX}"]

        def verify():
            for path in others:   # staged by someone else during the boot
                path.write_bytes(b"another run's")
            return True

        t.verify_and_shutdown = MagicMock(side_effect=verify)
        with patch(self.SLEEP), shell_answering():
            assert t.create_template(force=True) is True
        assert all(p.read_bytes() == b"another run's" for p in others)

    def test_a_failure_after_the_swap_says_the_old_template_is_gone(
            self, tmp_path: Path, captured_logs):
        t, template_dir, events = self._forced(tmp_path)
        # virt-install failed: no domain of that name afterwards
        with patch(self.SLEEP), \
                shell_answering(code=1, stderr="no space"):
            assert t.create_template(force=True) is False
        assert "undefine" in [e[0] for e in events]
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "was removed" in errors
        assert "no replacement is defined" in errors

    def test_a_replacement_that_failed_verification_is_not_called_absent(
            self, tmp_path: Path, captured_logs):
        """From the review: a replacement whose cloud-init verification
        failed, and which is still defined -- shut off, because it could not
        be undefined -- is refused by create-templates without --force, so
        "there is no template now" was wrong advice."""
        t, template_dir, events = self._forced(tmp_path)
        t.listings = [_result(stdout=f"{t.template_name}\n")]
        t.verify_and_shutdown.side_effect = TemplateError("marker not seen")
        execute = t.virsh.execute.side_effect

        def undefine_refused(cmd, *args, **kwargs):
            if cmd == "undefine" and "--remove-all-storage" not in args:
                events.append((cmd, *args))
                return _result(ok=False, stderr="error: domain is locked")
            return execute(cmd, *args, **kwargs)

        t.virsh.execute.side_effect = undefine_refused
        with patch(self.SLEEP), shell_answering(), \
                pytest.raises(TemplateError, match="could not be undefined"):
            t.create_template(force=True)
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "was removed" in errors
        assert "kept for inspection" in errors and "--force" in errors
        assert "no replacement is defined" not in errors

    def test_a_replacement_libvirt_cannot_be_asked_about_is_not_called_absent(
            self, tmp_path: Path, captured_logs):
        """From round 2 of the review: a failed `virsh list` read as "no
        such domain", and the message then claimed no replacement was
        defined, with advice to retry without --force."""
        t, template_dir, events = self._forced(tmp_path)
        del t._check_vm_exists   # the real lookup, for both questions
        t.listings = [_result(stdout=f"{t.template_name}\n"),
                      _result(ok=False, stderr="libvirt connection unavailable")]
        t.verify_and_shutdown.side_effect = TemplateError("marker not seen")
        with patch(self.SLEEP), shell_answering(), \
                pytest.raises(TemplateError):
            t.create_template(force=True)
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "was removed" in errors
        assert "could not be determined" in errors
        assert "no replacement is defined" not in errors
        assert "kept for inspection" not in errors

    @pytest.mark.parametrize("which", [0, 1], ids=["disk", "seed"])
    def test_a_failed_move_into_place_is_reported_and_cleaned_up(
            self, tmp_path: Path, which: int, captured_logs):
        """From the review: neither rename failure was exercised."""
        import boxman.providers.libvirt.cloudinit as cloudinit
        t, template_dir, events = self._forced(tmp_path)
        old_disk = template_dir / f"{t.template_name}.qcow2"
        old_seed = template_dir / "seed.iso"

        def execute(cmd, *args, **kwargs):
            events.append((cmd, *args))
            if cmd == "domstate":
                return _result(stdout="shut off")
            if cmd == "undefine":   # --remove-all-storage takes what it names
                old_disk.unlink()
                old_seed.unlink()
            return _result()   # `list`: no domain of that name

        t.virsh.execute = MagicMock(side_effect=execute)
        real_replace = os.replace
        moves: list = []

        def replace(src, dst):
            moves.append(src)
            if len(moves) == which + 1:
                raise OSError(28, "No space left on device")
            return real_replace(src, dst)

        with patch(self.SLEEP), \
                FakeShell() as shell, \
                patch.object(cloudinit.os, "replace", side_effect=replace):
            assert t.create_template(force=True) is False
        assert shell.calls == []   # no virt-install
        assert not list(template_dir.glob(f"*{t.STAGED_SUFFIX}"))
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "No space left" in errors and "was removed" in errors

    def test_files_an_interrupted_rebuild_staged_are_cleared_first(
            self, tmp_path: Path):
        """A rebuild interrupted after staging leaves its files behind,
        possibly owned by whoever ran it; they are not written into."""
        if os.geteuid() == 0:
            pytest.skip("root writes through any permission")
        t, template_dir, events = self._forced(tmp_path)
        for name in (f"{t.template_name}.qcow2", "seed.iso"):
            stale = template_dir / f"{name}{t.STAGED_SUFFIX}"
            stale.write_bytes(b"stale")
            stale.chmod(0o444)
        with patch(self.SLEEP), shell_answering():
            assert t.create_template(force=True) is True
        assert (template_dir / "seed.iso").read_bytes() == b"new seed"
        assert self._files(template_dir) == sorted(
            [f"{t.template_name}.qcow2", "seed.iso"])

    def test_a_fresh_build_reports_no_old_template(
            self, tmp_path: Path, captured_logs):
        t, template_dir, events = self._forced(tmp_path)
        t._check_vm_exists.return_value = False
        self._fail_seed(t, template_dir)
        with patch(self.SLEEP), shell_answering():
            assert t.create_template(force=True) is False
        errors = " ".join(r.getMessage() for r in captured_logs.records)
        assert "left as it was" not in errors and "was removed" not in errors


class TestShellQuoting:
    """
    Paths and names interpolated into shell command strings must be
    shlex-quoted (#85 item 6): a space or quote in a workdir, ISO path or
    template name must not split or break the command.
    """

    def test_seed_iso_paths_are_quoted(self, tmp_path: Path):
        t = _make_template(tmp_path)
        nocloud = tmp_path / "no cloud"
        nocloud.mkdir()
        seed = str(tmp_path / "se'ed.iso")
        with patch.object(t.virsh, "execute_shell",
                          return_value=_result(ok=True)) as shell:
            assert t.build_seed_iso(str(nocloud), seed) is True
        cmd = shell.call_args.args[0]
        assert shlex.quote(seed) in cmd
        assert shlex.quote(str(nocloud / "user-data")) in cmd
        assert shlex.quote(str(nocloud / "meta-data")) in cmd

    def test_seed_iso_fallback_paths_are_quoted(self, tmp_path: Path):
        t = _make_template(tmp_path)
        nocloud = tmp_path / "no cloud"
        nocloud.mkdir()
        calls: list[str] = []

        def fake(cmd, *_a, **_kw):
            calls.append(cmd)
            return _result(ok="genisoimage" in cmd)  # cloud-localds fails

        with patch.object(t.virsh, "execute_shell", side_effect=fake):
            assert t.build_seed_iso(str(nocloud), str(tmp_path / "s.iso")) is True
        genisoimage = next(c for c in calls if "genisoimage" in c)
        assert shlex.quote(str(nocloud / "user-data")) in genisoimage

    def test_rsync_paths_are_quoted(self, tmp_path: Path):
        t = _make_template(tmp_path)
        with patch.object(t.virsh, "execute_shell",
                          return_value=_result(ok=True)) as shell:
            assert t._copy_local("/tmp/a b.qcow2", "/tmp/c d.qcow2") is True
        cmd = shell.call_args.args[0]
        assert shlex.quote("/tmp/a b.qcow2") in cmd
        assert shlex.quote("/tmp/c d.qcow2") in cmd

    def test_curl_command_quotes_dst_and_url(self, tmp_path: Path):
        t = _make_template(tmp_path)

        with FakeShell() as shell, \
                patch("boxman.utils.http_download.os.path.isfile",
                      return_value=True), \
                patch("boxman.utils.http_download.os.path.getsize",
                      return_value=10):
            # curl's download counts only on the 2xx it prints with -w (#224)
            shell.on("curl", stdout="200")
            assert t._download_image(
                "http://x/y iso.qcow2", "/tmp/d st.img") is True
        curl = shell.ran("curl").command
        assert f"-o {shlex.quote('/tmp/d st.img')}" in curl
        assert shlex.quote("http://x/y iso.qcow2") in curl

    def test_virt_install_command_quotes_name_and_paths(self, tmp_path: Path):
        t = _make_template(tmp_path, template_name="my tmpl")
        t._check_vm_exists = MagicMock(return_value=False)
        TestCreateTemplateSafeguards._stub_success_path(t)
        with patch.object(t.virsh, "execute", return_value=_result()), \
                shell_answering() as shell:
            assert t.create_template() is True
        cmd = shell.commands[-1]
        assert "--name='my tmpl'" in cmd
        dst_image = os.path.join(t.workdir, "my tmpl", "my tmpl.qcow2")
        assert f"path={shlex.quote(dst_image)}" in cmd
        seed = os.path.join(t.workdir, "my tmpl", "seed.iso")
        assert f"path={shlex.quote(seed)}" in cmd


class TestACachedImageIsCheckedWhereItIsUsed:
    """
    #227 review: ``_fetch_remote_image`` checked the cached file, then
    copied it by its path. Another run's download, of the same URL but other
    bytes (a mutable "current" image, an OCI tag), can be renamed onto that
    path in between, and the template was built from bytes nobody checked.
    """

    IMAGE = b"the image its checksum names " * 64
    OTHER = b"another run's download of the same URL " * 64

    def _template(self, tmp_path: Path) -> CloudInitTemplate:
        return _make_template(
            tmp_path, image_cache=ImageCache(cache_dir=str(tmp_path / "cache")),
            image_checksum=f"sha256:{hashlib.sha256(self.IMAGE).hexdigest()}")

    def _download(self, url, dst):
        Path(dst).write_bytes(self.IMAGE)
        return True

    def test_an_image_replaced_between_the_check_and_the_copy(self, tmp_path: Path):
        t = self._template(tmp_path)
        dst = tmp_path / "staged.qcow2"

        def copy_after_another_run_published(src, to):
            # another run renames its finished download onto the cache path
            other = Path(src).with_name("other.part")
            other.write_bytes(self.OTHER)
            os.replace(other, src)
            shutil.copyfile(src, to)
            return True

        with patch.object(t, "_copy_local", side_effect=copy_after_another_run_published):
            ok = t._fetch_remote_image("https://example.com/distro.qcow2", str(dst),
                                       download_fn=self._download)

        assert (ok, dst.exists()) == (False, False)

    def test_an_image_that_stays_put_is_copied(self, tmp_path: Path):
        t = self._template(tmp_path)
        dst = tmp_path / "staged.qcow2"

        def copy(src, to):
            shutil.copyfile(src, to)
            return True

        with patch.object(t, "_copy_local", side_effect=copy):
            ok = t._fetch_remote_image("https://example.com/distro.qcow2", str(dst),
                                       download_fn=self._download)

        assert (ok, dst.read_bytes()) == (True, self.IMAGE)


class TestAnOciPullIsStagedBesideItsDestination:
    """oras pulls into a directory made beside *dst_path*, so the disk is
    renamed onto it within one filesystem. That directory was made beside
    ``os.path.abspath(dst_path)``, which folds ``link/..`` as text into
    another directory, created when missing (#260)."""

    def test_a_destination_spelled_through_a_symlink_and_dotdot(
            self, tmp_path: Path):
        actual = tmp_path / "actual"
        (actual / "deep").mkdir(parents=True)
        (actual / "cache").mkdir()
        (tmp_path / "link").symlink_to(actual / "deep",
                                       target_is_directory=True)
        dst = os.path.join(str(tmp_path), "link", "..", "cache", "disk.qcow2")
        pulled_into = []

        def pull(_image_ref, out_dir):
            pulled_into.append(out_dir)
            disk = Path(out_dir) / "disk.qcow2"
            disk.write_bytes(b"qcow2")
            return str(disk)

        with patch("boxman.images.oci_pull.pull_oci_image",
                   side_effect=pull):
            ok = _make_template(tmp_path)._download_oci_image(
                "oci://registry.example.com/repo:tag", dst)

        assert ok is True
        assert os.path.samefile(os.path.dirname(pulled_into[0]),
                                actual / "cache")
        assert not (tmp_path / "cache").exists()
        assert [p.name for p in (actual / "cache").iterdir()] == ["disk.qcow2"]
        assert (actual / "cache" / "disk.qcow2").read_bytes() == b"qcow2"
