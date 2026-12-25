"""
What a command was asked to show is printed by a plain run: a report's rows
and its empty line, a dry run's plan, the outcome. It is logged at
``status``, the default level: ``-v`` and ``-vv`` print it once, and ``-q``
hides it. Logged at ``info``, a plain run printed nothing of it and exited 0.

Each command runs through ``main()``, with the logger's own handler and
formatter, so a line is seen as the user sees it: no level prefix. The
commands boxman would run are answered by ``fake_shell``; one it is given no
answer for fails the test.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from boxman import config_cache, log
from conftest import _run_cli

LEVELS = pytest.mark.parametrize(
    "level", [[], ["-v"], ["-vv"], ["-q"]],
    ids=["default", "verbose", "debug", "quiet"])


class _Stdout:
    """``sys.stdout``, whichever it is when it is written to."""

    def write(self, text: str) -> int:
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


@pytest.fixture
def printed(capsys, monkeypatch, fake_shell) -> Iterator[pytest.CaptureFixture]:
    """
    What boxman prints, stream by stream. Its console handler holds the
    stdout boxman was imported under, which is not this test's: it writes
    to this test's instead. No command is answered: one that is run fails
    the test.
    """
    for handler in log.handlers:
        if type(handler) is logging.StreamHandler:
            monkeypatch.setattr(handler, "stream", _Stdout())
    monkeypatch.delenv("BOXMAN_VERBOSITY", raising=False)
    # main() sets the level it is given, and leaves it so
    previous = log.level
    yield capsys
    log.setLevel(previous)


def _shown(out: str, level: list[str], expected: str) -> None:
    """*expected* is all a plain run prints, and all ``-v`` prints; ``-vv``
    prints it once, among its debug lines; ``-q`` prints nothing."""
    if level == ["-q"]:
        assert out == ""
    elif level == ["-vv"]:
        assert out.count(expected) == 1, out
        rest = out.replace(expected, "", 1).splitlines()
        assert all(line.startswith("[") for line in rest), rest
    else:
        assert out == expected


# ---------------------------------------------------------------------------
# boxman list
# ---------------------------------------------------------------------------

PROJECTS = {"demo": {
    "conf": "{conf}", "runtime": "local",
    "networks": {"bprj__demo__bprj_c1_net1": {
        "ip_address": "192.168.50.1", "bridge_name": "virbr50"}}}}


def _register(tmp_path: Path) -> str:
    """A project in the cache, with one network, as ``provision`` records
    it; the path of its conf."""
    conf = str(tmp_path / "demo" / "conf.yml")
    cache = Path(config_cache.DEFAULT_CACHE_DIR).expanduser()
    cache.mkdir(parents=True)
    (cache / "projects.json").write_text(
        json.dumps(PROJECTS).replace("{conf}", conf))
    return conf


def _listing(conf: str) -> str:
    return ("\n"
            "Registered projects:\n"
            "\n"
            "  demo\n"
            f"    config:  {conf}\n"
            "    runtime: local\n"
            "    networks:\n"
            "      - bprj__demo__bprj_c1_net1\n"
            "          ip: 192.168.50.1  bridge: virbr50\n"
            "\n")


@LEVELS
def test_list_prints_the_projects(tmp_path, printed, level):
    """As ``--pretty`` lays them out, without a prefix; once at ``-v``."""
    conf = _register(tmp_path)

    assert _run_cli(["list", *level]) == 0

    out, err = printed.readouterr()
    _shown(out, level, _listing(conf))
    assert err == ""


@LEVELS
def test_list_says_when_there_is_no_project(printed, level):
    assert _run_cli(["list", *level]) == 0

    out, err = printed.readouterr()
    _shown(out, level, "No projects registered.\n")
    assert err == ""


@pytest.mark.parametrize("terminal,color,coloured", [
    (True, [], True),
    (True, ["--color", "no"], False),
    (False, [], False),
    (False, ["--color", "yes"], False),
], ids=["terminal", "terminal-color-no", "pipe", "pipe-color-yes"])
def test_a_plain_list_is_coloured_only_on_a_terminal(
        tmp_path, printed, monkeypatch, terminal, color, coloured):
    conf = _register(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)

    assert _run_cli(["list", *color]) == 0

    out, _err = printed.readouterr()
    if coloured:
        assert out.splitlines()[1] == "\033[1mRegistered projects:\033[0m"
        assert "  \033[1;36mdemo\033[0m\n" in out
    else:
        assert out == _listing(conf)


@pytest.mark.parametrize("level", [[], ["-q"]], ids=["default", "quiet"])
def test_list_pretty_prints_as_it_did(tmp_path, printed, level):
    """``--pretty`` prints, whatever the level, in colour unless told not
    to, on a terminal or not."""
    conf = _register(tmp_path)

    assert _run_cli(["list", "--pretty", "--color", "no", *level]) == 0
    assert printed.readouterr().out == _listing(conf)

    assert _run_cli(["list", "--pretty", *level]) == 0
    out = printed.readouterr().out
    assert "\033[1mRegistered projects:\033[0m\n" in out
    assert "    \033[2mconfig:\033[0m  " + conf + "\n" in out


@LEVELS
def test_list_json_prints_the_document_alone(tmp_path, printed, level):
    conf = _register(tmp_path)

    assert _run_cli(["list", "--json", *level]) == 0

    out, err = printed.readouterr()
    assert json.loads(out) == json.loads(
        json.dumps(PROJECTS).replace("{conf}", conf))
    # what -vv logs goes to stderr
    assert all(line.startswith("[") for line in err.splitlines()), err


def test_list_pretty_table_heads_its_columns(tmp_path, printed):
    """The header row is the column names, in bold in colour; it began with
    ``True``, the flag that asked for bold."""
    conf = _register(tmp_path)
    widths = (7, len(conf), 7, len("bprj__demo__bprj_c1_net1 (ip=192.168.50.1, br=virbr50)"))
    header = "  ".join(name.ljust(width) for name, width in zip(
        ("PROJECT", "CONFIG", "RUNTIME", "NETWORKS"), widths, strict=True))

    assert _run_cli(["list", "--pretty", "table", "--color", "no"]) == 0
    assert printed.readouterr().out.splitlines()[1] == header

    assert _run_cli(["list", "--pretty", "table"]) == 0
    assert printed.readouterr().out.splitlines()[1] == f"\033[1m{header}\033[0m"
