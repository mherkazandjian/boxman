"""
A manifest fetched over HTTP is put in a temporary directory of its own,
``boxman-manifest-*``, which has to outlive the fetch: the import resolves
the manifest's relative paths against it.

Nothing removed it. Every ``import-image`` from a remote manifest left one
behind, and a download that failed left an empty one. These tests pin who
removes it: the fetch itself whenever it fails, and whoever asked for the
manifest once the import has ended, whether it worked or not.
"""

from __future__ import annotations

import json
import os
import tempfile
import types
from pathlib import Path

import pytest

from boxman.exceptions import ImageImportError
from boxman.providers.libvirt import import_image
from boxman.providers.libvirt.import_image import ImageImporter
from boxman.providers.libvirt.session import LibVirtSession
from conftest import _run_cli

URI = "https://images.example/pkg/manifest.json"
MANIFEST = {"xml_path": "vm/vm.xml", "image_path": "vm/disk.qcow2",
            "provider": "libvirt"}


@pytest.fixture(autouse=True)
def _a_tempdir_of_its_own(private_tempdir):
    """What is left under ``tempfile.gettempdir()`` is this test's alone."""


def manifest_dirs() -> list[Path]:
    """The ``boxman-manifest-*`` directories there are now."""
    return sorted(Path(tempfile.gettempdir()).glob("boxman-manifest-*"))


def serve(monkeypatch, body: str | None = json.dumps(MANIFEST),
          raises: BaseException | None = None) -> None:
    """Have the download write *body*, fail (None), or raise."""
    def download(url, dst):
        if raises is not None:
            raise raises
        if body is None:
            return False
        Path(dst).write_text(body)
        return True
    monkeypatch.setattr(import_image, "download_url", download)


class TestTheFetch:

    def test_a_manifest_that_downloads_is_kept_for_the_caller(
            self, monkeypatch):
        serve(monkeypatch)
        manifest, local_path = ImageImporter.load_manifest_from_uri(URI)

        assert manifest == MANIFEST
        (kept,) = manifest_dirs()
        assert Path(local_path) == kept / "manifest.json"
        assert json.loads(Path(local_path).read_text()) == MANIFEST

    @pytest.mark.parametrize("how, error", [
        ({"body": None}, ValueError),
        ({"raises": OSError("connection reset")}, OSError),
        ({"raises": KeyboardInterrupt()}, KeyboardInterrupt),
        ({"body": "{not json"}, ValueError),
        ({"body": json.dumps({"xml_path": "vm.xml"})}, ValueError),
        ({"body": json.dumps({**MANIFEST, "provider": "warpdrive"})},
         ValueError),
    ], ids=["the-download-fails", "the-download-raises", "a-ctrl-c",
            "not-json", "a-field-is-missing", "an-unsupported-provider"])
    def test_a_fetch_that_fails_leaves_no_directory(
            self, monkeypatch, how, error):
        """There is no path to hand the caller, so nobody else could."""
        serve(monkeypatch, **how)
        with pytest.raises(error):
            ImageImporter.load_manifest_from_uri(URI)
        assert manifest_dirs() == []

    def test_a_scheme_that_is_not_supported_makes_none(self):
        with pytest.raises(ValueError, match="unsupported manifest URI scheme"):
            ImageImporter.load_manifest_from_uri("ftp://images.example/m.json")
        assert manifest_dirs() == []


class TestRemovingIt:

    def test_the_caller_removes_it_by_the_path_it_was_given(self, monkeypatch):
        serve(monkeypatch)
        _manifest, local_path = ImageImporter.load_manifest_from_uri(URI)

        ImageImporter.remove_downloaded_manifest(local_path)
        assert manifest_dirs() == []

    def test_only_that_one(self, monkeypatch):
        serve(monkeypatch)
        _manifest, first = ImageImporter.load_manifest_from_uri(URI)
        _manifest, second = ImageImporter.load_manifest_from_uri(URI)

        ImageImporter.remove_downloaded_manifest(first)
        assert manifest_dirs() == [Path(second).parent]

    def test_with_no_path_every_one_still_there_is_removed(self, monkeypatch):
        serve(monkeypatch)
        ImageImporter.load_manifest_from_uri(URI)
        ImageImporter.load_manifest_from_uri(URI)

        ImageImporter.remove_downloaded_manifest()
        assert manifest_dirs() == []

    def test_a_local_manifest_and_its_directory_are_never_removed(
            self, tmp_path):
        """Not even from a directory that is named like a download's."""
        package = tmp_path / "boxman-manifest-mine"
        package.mkdir()
        (package / "manifest.json").write_text(json.dumps(MANIFEST))
        (package / "disk.qcow2").write_bytes(b"a disk")

        _manifest, local_path = ImageImporter.load_manifest_from_uri(
            f"file://{package / 'manifest.json'}")
        assert local_path == str(package / "manifest.json")

        ImageImporter.remove_downloaded_manifest(local_path)
        ImageImporter.remove_downloaded_manifest()
        assert sorted(path.name for path in package.iterdir()) == [
            "disk.qcow2", "manifest.json"]

    def test_a_path_that_was_removed_is_not_removed_again(self, monkeypatch):
        """Something else may have made a directory there since."""
        serve(monkeypatch)
        _manifest, local_path = ImageImporter.load_manifest_from_uri(URI)
        ImageImporter.remove_downloaded_manifest(local_path)

        os.mkdir(os.path.dirname(local_path))
        ImageImporter.remove_downloaded_manifest(local_path)
        ImageImporter.remove_downloaded_manifest()
        assert manifest_dirs() == [Path(local_path).parent]


@pytest.fixture
def imports(monkeypatch):
    """Stand in for the import itself. Records, for each import, whether
    the manifest was there while it ran; ``fail`` makes the next one fail."""
    seen = types.SimpleNamespace(manifest_was_there=[], fail=False)

    def init(self, **kwargs):
        self.manifest_path = kwargs["manifest_path"]

    def run_import(self):
        seen.manifest_was_there.append(os.path.isfile(self.manifest_path))
        if seen.fail:
            raise ImageImportError("the disk could not be copied")

    monkeypatch.setattr(ImageImporter, "__init__", init)
    monkeypatch.setattr(ImageImporter, "import_image", run_import)
    return seen


def session_import(**kwargs) -> None:
    """``LibVirtSession.import_image`` on a session that has only a URI."""
    LibVirtSession.import_image(
        types.SimpleNamespace(uri="qemu:///system"), manifest_uri=URI,
        vm_name="vm01", vm_dir="/nowhere", **kwargs)


class TestASessionThatFetchedIt:

    def test_removes_it_when_the_import_has_worked(self, monkeypatch, imports):
        serve(monkeypatch)
        session_import()
        assert imports.manifest_was_there == [True]
        assert manifest_dirs() == []

    def test_removes_it_when_the_import_has_failed(self, monkeypatch, imports):
        serve(monkeypatch)
        imports.fail = True
        with pytest.raises(ImageImportError, match="could not be copied"):
            session_import()
        assert imports.manifest_was_there == [True]
        assert manifest_dirs() == []

    def test_leaves_one_its_caller_fetched_to_the_caller(
            self, monkeypatch, imports):
        serve(monkeypatch)
        _manifest, local_path = ImageImporter.load_manifest_from_uri(URI)

        session_import(manifest_local_path=local_path)
        assert manifest_dirs() == [Path(local_path).parent]

    def test_a_fetch_that_fails_is_an_import_error_and_leaves_nothing(
            self, monkeypatch, imports):
        serve(monkeypatch, body=None)
        with pytest.raises(ImageImportError, match="failed to download"):
            session_import()
        assert imports.manifest_was_there == []
        assert manifest_dirs() == []


class TestTheCommandLine:
    """``import-image`` fetches the manifest itself to learn the provider,
    unless ``--provider`` names it, and then the session fetches it."""

    @staticmethod
    def argv(tmp_path: Path, *more: str) -> list[str]:
        conf = tmp_path / "boxman.yml"
        conf.write_text("runtime: local\n")
        return ["--boxman-conf", str(conf), "import-image", "--uri", URI,
                "--directory", str(tmp_path / "dst"), *more]

    @pytest.mark.parametrize("more", [(), ("--provider", "libvirt")],
                             ids=["the-cli-fetches", "the-session-fetches"])
    def test_nothing_is_left_when_the_import_has_worked(
            self, tmp_path, monkeypatch, imports, more):
        serve(monkeypatch)
        assert _run_cli(self.argv(tmp_path, *more)) == 0
        assert imports.manifest_was_there == [True]
        assert manifest_dirs() == []

    @pytest.mark.parametrize("more", [(), ("--provider", "libvirt")],
                             ids=["the-cli-fetches", "the-session-fetches"])
    def test_nothing_is_left_when_the_import_has_failed(
            self, tmp_path, monkeypatch, imports, more):
        serve(monkeypatch)
        imports.fail = True
        assert _run_cli(self.argv(tmp_path, *more)) == 2
        assert imports.manifest_was_there == [True]
        assert manifest_dirs() == []

    def test_nothing_is_left_when_the_command_ends_before_the_import(
            self, tmp_path, monkeypatch, imports):
        """The manifest is fetched, and then no session can be built."""
        serve(monkeypatch)

        def no_session(provider_type, config):
            raise ValueError("no session for you")
        monkeypatch.setattr("boxman.scripts.app.create_session", no_session)

        assert _run_cli(self.argv(tmp_path)) == 2
        assert imports.manifest_was_there == []
        assert manifest_dirs() == []
