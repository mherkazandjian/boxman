"""
A machine boxman has provisioned nothing on yet: it has no projects cache
file (``projects.json``, which :class:`~boxman.config_cache.BoxmanCache`
keeps under ``~/.config/boxman/cache``). Every machine starts so, and every
test here runs on one: its ``HOME`` is empty, and the cache dir it is given
(``conftest.py``) is not there until something writes to it.

boxman reads the missing file as an empty cache, and says nothing about it.
It used to leave the cache it had read as ``None``: ``update`` then ended in
an ``AttributeError`` traceback as it reconciled its networks, and
``destroy`` and ``deprovision`` in a ``TypeError`` once their teardown was
done. It warned about the missing file too, on stdout, where ``list --json``
printed the JSON for ``jq``.

A ``--json`` mode keeps stdout for its JSON: what boxman logs during the run
goes to stderr.

Each sub-command runs through ``main()``. Every command boxman runs succeeds
and prints nothing.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

from boxman import config_cache
from boxman.exceptions import BoxmanError
from boxman.manager import BoxmanManager
from conftest import _run_cli

PROJECT = """\
project: pairs
workspace:
  path: {ws}
provider:
  libvirt:
    use_sudo: false
clusters:
  c1:
    workdir: {ws}/c1
    base_image: some-template
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
      mgmt:
        network: 10.77.0.0/24
    vms:
      vm01:
        hostname: vm01
        network_adapters:
          - network_source: mgmt
"""
NETWORK = "bprj__pairs__bprj__clstr__c1__clstr__mgmt"


def _cache_file() -> Path:
    return Path(config_cache.DEFAULT_CACHE_DIR).expanduser() / "projects.json"


def _warnings(captured_logs) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno == logging.WARNING]


@pytest.fixture
def conf(tmp_path, monkeypatch, fake_shell) -> Path:
    """The project's ``conf.yml``, on a machine that has no ``~/.config/boxman``
    at all, where every command succeeds and prints nothing."""
    assert not (Path.home() / ".config" / "boxman").exists()
    assert not _cache_file().exists()
    fake_shell.on(when=lambda call: True)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    path = tmp_path / "conf.yml"
    path.write_text(PROJECT.replace("{ws}", str(tmp_path / "ws")))
    monkeypatch.chdir(tmp_path)
    return path


class _Stdout:
    """``sys.stdout``, whichever it is when it is written to."""

    def write(self, text: str) -> int:
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


@pytest.fixture
def printed(capsys, monkeypatch) -> pytest.CaptureFixture:
    """
    What boxman prints, stream by stream. Its console handler holds the
    stdout boxman was imported under, which is not this test's: it writes
    to this test's instead, as a boxman process's writes to the process's.
    """
    for handler in logging.getLogger("boxman").handlers:
        if type(handler) is logging.StreamHandler:
            monkeypatch.setattr(handler, "stream", _Stdout())
    return capsys


def test_nothing_is_said_about_it(conf, captured_logs):
    assert _run_cli(["list"]) == 0
    assert _warnings(captured_logs) == []


class TestUpdate:

    def test_defines_the_network_and_records_it(
            self, conf, monkeypatch, fake_shell):
        """``update`` reconciles the project's networks, and ends there."""
        reconciled = []

        def stop(self, results):
            reconciled.append(dict(results))
            raise BoxmanError("reconciled")
        monkeypatch.setattr(BoxmanManager, "report_network_results", stop)

        assert _run_cli(["--conf", str(conf), "update"]) == 2

        assert reconciled == [{NETWORK: "created"}]
        assert fake_shell.ran("virsh", "net-define")
        cached = json.loads(_cache_file().read_text())
        assert list(cached["pairs"]["networks"]) == [NETWORK]


class TestTeardown:
    """A project whose workspace is there, but whose entry in the cache is
    not: provisioned under another ``HOME``, or the cache removed since."""

    @pytest.mark.parametrize("argv", [["destroy", "-y"], ["deprovision"]],
                             ids=["destroy", "deprovision"])
    def test_ends_once_the_teardown_is_done(
            self, conf, tmp_path, captured_logs, argv):
        (tmp_path / "ws" / "c1").mkdir(parents=True)

        assert _run_cli(["--conf", str(conf), *argv]) == 0

        assert ("project 'pairs' is not in the cache, nothing to unregister"
                in _warnings(captured_logs))
        assert not _cache_file().exists()


class TestJsonModes:

    @pytest.mark.parametrize("verbosity", [[], ["-v"]], ids=["default", "-v"])
    def test_list_prints_the_empty_cache_alone(self, conf, printed, verbosity):
        """It reads the cache and writes none, so it makes no cache
        directory, and with -v says nothing of one."""
        assert _run_cli(["list", "--json", *verbosity]) == 0

        out, err = printed.readouterr()
        assert out == "{}\n"
        assert err == ""
        assert not Path(config_cache.DEFAULT_CACHE_DIR).expanduser().exists()

    @pytest.mark.parametrize("verbosity", [[], ["-v"]], ids=["default", "-v"])
    def test_conf_prints_one_json_document(self, conf, printed, verbosity):
        assert _run_cli(["--conf", str(conf), "conf", "--json", *verbosity]) == 0

        out, err = printed.readouterr()
        assert isinstance(json.loads(out), dict)
        assert ("created default boxman config at" in err) == bool(verbosity)

    def test_the_next_command_logs_to_stdout_again(self, conf, printed):
        """``main()`` puts the log back, for a caller that runs another."""
        assert _run_cli(["list", "--json"]) == 0
        assert _run_cli(["list", "-v"]) == 0

        out, err = printed.readouterr()
        assert out == "{}\nNo projects registered.\n"
        assert err == ""

    @pytest.mark.parametrize("project, code, error", [
        (None, 2, "project config not found: "),
        ("{}\n", 2, "conf.yml names no project: add a line 'project: <name>'"),
    ], ids=["typed-error", "empty-project"])
    def test_an_error_is_told_on_stderr(self, tmp_path, monkeypatch, printed,
                                        project, code, error):
        """It is not silenced, as ``ps --json``'s is, whether ``main()``
        reports it or the run does."""
        if project is not None:
            (tmp_path / "conf.yml").write_text(project)
        monkeypatch.chdir(tmp_path)

        assert _run_cli(["conf", "--json"]) == code

        out, err = printed.readouterr()
        assert out == ""
        assert error in err
