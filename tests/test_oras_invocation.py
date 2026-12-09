"""
How boxman runs the ``oras`` CLI, and what it says when that fails.

Pull-side commands (manifest fetch, blob fetch, pull) and the push run oras
the same way and report a failure in the same words. The push alone runs it
from the image's directory. oras is answered by the fake shell, which stands
wherever boxman starts a process, so these hold wherever the call is made
from.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from boxman.providers.libvirt import oci_pull
from boxman.providers.libvirt.oci_push import push_oci_image
from fakes.shell import FakeShell
from fakes.shell_doubles import shell_answering

pytestmark = pytest.mark.unit

REF = "registry.example/team/img:1.0"
NOT_FOUND = "oras CLI not found. Please install 'oras' and ensure it is on PATH."


def _done(returncode: int = 0, stdout="out\n", stderr=" err \n"):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _qcow2(tmp_path: Path) -> Path:
    disk = tmp_path / "images dir" / "disk.qcow2"
    disk.parent.mkdir()
    disk.write_bytes(b"qcow2")
    return disk


class TestThePullSide:
    CMD = ["oras", "manifest", "fetch", REF]

    def test_it_is_run_captured_from_where_boxman_is(self):
        with shell_answering("oras", stdout="out\n", stderr=" err \n") as shell:
            done = oci_pull._run_oras(self.CMD, action="manifest fetch", ref=REF)
        # captured, as text: what oras printed is what comes back
        assert (done.returncode, done.stdout, done.stderr) == (
            0, "out\n", " err \n")
        (ran,) = shell.calls
        assert ran.argv == self.CMD
        assert "cwd" not in ran.kwargs

    @pytest.mark.parametrize("stdout, stderr, shown_out, shown_err", [
        ("out\n", " err \n", "out", "err"),
        (None, None, "", ""),
    ])
    def test_a_failed_exit_says_what_was_run_and_what_came_back(
            self, stdout, stderr, shown_out, shown_err):
        # under subprocess.run's own name: an output of None is something
        # only a stand-in for it can hand back, and the fake shell is not one
        with patch("subprocess.run", return_value=_done(3, stdout, stderr)):
            with pytest.raises(RuntimeError) as raised:
                oci_pull._run_oras(self.CMD, action="manifest fetch", ref=REF)
        assert str(raised.value) == (
            f"oras manifest fetch failed for '{REF}'.\n"
            f"command: oras manifest fetch {REF}\n"
            "exit code: 3\n"
            f"stdout:\n{shown_out}\n"
            f"stderr:\n{shown_err}\n")
        assert raised.value.__cause__ is None

    def test_a_missing_cli_says_so(self):
        missing = FileNotFoundError(2, "No such file or directory", "oras")
        with shell_answering("oras", raises=missing):
            with pytest.raises(RuntimeError) as raised:
                oci_pull._run_oras(self.CMD, action="pull", ref=REF)
        assert str(raised.value) == NOT_FOUND
        assert raised.value.__cause__ is missing

    def test_any_other_error_of_running_it_is_not_caught(self):
        with shell_answering("oras", raises=PermissionError("oras")):
            with pytest.raises(PermissionError):
                oci_pull._run_oras(self.CMD, action="pull", ref=REF)


class TestThePush:

    def test_it_is_run_captured_from_the_images_directory(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        with shell_answering("oras", "push") as shell:
            assert push_oci_image(REF, str(disk)) is None
        (ran,) = shell.calls
        assert ran.argv == ["oras", "push", REF, "disk.qcow2"]
        assert ran.kwargs["cwd"] == str(disk.parent)
        # captured, as text: what a push that failed printed is in the error
        with shell_answering("oras", "push", code=1, stderr="denied\n"):
            with pytest.raises(RuntimeError, match="stderr:\ndenied\n"):
                push_oci_image(REF, str(disk))

    def test_the_metadata_file_is_pushed_by_its_name_too(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        (disk.parent / "vmimage.json").write_text("{}")
        with shell_answering("oras", "push") as shell:
            push_oci_image(REF, str(disk), metadata_path="vmimage.json")
        (ran,) = shell.calls
        assert ran.argv == ["oras", "push", REF, "disk.qcow2", "vmimage.json"]
        assert ran.kwargs["cwd"] == str(disk.parent)

    def test_the_reference_is_given_to_oras_as_it_was_written(self, tmp_path: Path):
        # pull and inspect strip an oci:// scheme; push never has
        disk = _qcow2(tmp_path)
        with shell_answering("oras", "push") as shell:
            push_oci_image(f"oci://{REF}", str(disk))
        assert shell.ran("oras", "push").argv == [
            "oras", "push", f"oci://{REF}", "disk.qcow2"]

    @pytest.mark.parametrize("stdout, stderr, shown_out, shown_err", [
        ("out\n", " err \n", "out", "err"),
        (None, None, "", ""),
    ])
    def test_a_failed_exit_says_what_was_run_and_what_came_back(
            self, tmp_path: Path, stdout, stderr, shown_out, shown_err):
        disk = _qcow2(tmp_path)
        # under subprocess.run's own name, for the output of None (see above)
        with patch("subprocess.run", return_value=_done(1, stdout, stderr)):
            with pytest.raises(RuntimeError) as raised:
                push_oci_image(REF, str(disk))
        assert str(raised.value) == (
            f"oras push failed for '{REF}'.\n"
            f"command: oras push {REF} disk.qcow2\n"
            "exit code: 1\n"
            f"stdout:\n{shown_out}\n"
            f"stderr:\n{shown_err}\n")
        assert raised.value.__cause__ is None

    def test_a_missing_cli_says_so(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        missing = FileNotFoundError(2, "No such file or directory", "oras")
        with shell_answering("oras", raises=missing):
            with pytest.raises(RuntimeError) as raised:
                push_oci_image(REF, str(disk))
        assert str(raised.value) == NOT_FOUND
        assert raised.value.__cause__ is missing

    def test_any_other_error_of_running_it_is_not_caught(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        with shell_answering("oras", raises=PermissionError("oras")):
            with pytest.raises(PermissionError):
                push_oci_image(REF, str(disk))

    def test_a_missing_image_is_refused_before_oras_runs(self, tmp_path: Path):
        with FakeShell() as shell:
            with pytest.raises(RuntimeError, match="qcow2 file not found"):
                push_oci_image(REF, str(tmp_path / "none.qcow2"))
        assert shell.calls == []
