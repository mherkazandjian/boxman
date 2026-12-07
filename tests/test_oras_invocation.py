"""
How boxman runs the ``oras`` CLI, and what it says when that fails.

Pull-side commands (manifest fetch, blob fetch, pull) and the push run oras
the same way and report a failure in the same words. The push alone runs it
from the image's directory. ``subprocess.run`` is replaced for the whole
process here, so these hold wherever the call is made from.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from boxman.providers.libvirt import oci_pull
from boxman.providers.libvirt.oci_push import push_oci_image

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
        done = _done()
        with patch("subprocess.run", return_value=done) as run:
            assert oci_pull._run_oras(self.CMD, action="manifest fetch", ref=REF) is done
        run.assert_called_once_with(
            self.CMD, check=False, capture_output=True, text=True)

    @pytest.mark.parametrize("stdout, stderr, shown_out, shown_err", [
        ("out\n", " err \n", "out", "err"),
        (None, None, "", ""),
    ])
    def test_a_failed_exit_says_what_was_run_and_what_came_back(
            self, stdout, stderr, shown_out, shown_err):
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
        with patch("subprocess.run", side_effect=missing):
            with pytest.raises(RuntimeError) as raised:
                oci_pull._run_oras(self.CMD, action="pull", ref=REF)
        assert str(raised.value) == NOT_FOUND
        assert raised.value.__cause__ is missing

    def test_any_other_error_of_running_it_is_not_caught(self):
        with patch("subprocess.run", side_effect=PermissionError("oras")):
            with pytest.raises(PermissionError):
                oci_pull._run_oras(self.CMD, action="pull", ref=REF)


class TestThePush:

    def test_it_is_run_captured_from_the_images_directory(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        with patch("subprocess.run", return_value=_done()) as run:
            assert push_oci_image(REF, str(disk)) is None
        run.assert_called_once_with(
            ["oras", "push", REF, "disk.qcow2"], cwd=str(disk.parent),
            check=False, capture_output=True, text=True)

    def test_the_metadata_file_is_pushed_by_its_name_too(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        (disk.parent / "vmimage.json").write_text("{}")
        with patch("subprocess.run", return_value=_done()) as run:
            push_oci_image(REF, str(disk), metadata_path="vmimage.json")
        run.assert_called_once_with(
            ["oras", "push", REF, "disk.qcow2", "vmimage.json"],
            cwd=str(disk.parent), check=False, capture_output=True, text=True)

    def test_the_reference_is_given_to_oras_as_it_was_written(self, tmp_path: Path):
        # pull and inspect strip an oci:// scheme; push never has
        disk = _qcow2(tmp_path)
        with patch("subprocess.run", return_value=_done()) as run:
            push_oci_image(f"oci://{REF}", str(disk))
        assert run.call_args.args[0] == ["oras", "push", f"oci://{REF}", "disk.qcow2"]

    @pytest.mark.parametrize("stdout, stderr, shown_out, shown_err", [
        ("out\n", " err \n", "out", "err"),
        (None, None, "", ""),
    ])
    def test_a_failed_exit_says_what_was_run_and_what_came_back(
            self, tmp_path: Path, stdout, stderr, shown_out, shown_err):
        disk = _qcow2(tmp_path)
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
        with patch("subprocess.run", side_effect=missing):
            with pytest.raises(RuntimeError) as raised:
                push_oci_image(REF, str(disk))
        assert str(raised.value) == NOT_FOUND
        assert raised.value.__cause__ is missing

    def test_any_other_error_of_running_it_is_not_caught(self, tmp_path: Path):
        disk = _qcow2(tmp_path)
        with patch("subprocess.run", side_effect=PermissionError("oras")):
            with pytest.raises(PermissionError):
                push_oci_image(REF, str(disk))

    def test_a_missing_image_is_refused_before_oras_runs(self, tmp_path: Path):
        with patch("subprocess.run") as run:
            with pytest.raises(RuntimeError, match="qcow2 file not found"):
                push_oci_image(REF, str(tmp_path / "none.qcow2"))
        run.assert_not_called()
