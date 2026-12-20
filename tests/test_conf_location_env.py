"""
``BOXMAN_CONF_FILE`` / ``BOXMAN_CONF_DIR``, which a conf's templates read with
``env()``, name the conf being loaded; a value the user set stays.

``load_config()`` set them with ``setdefault``, so once set they stayed: the
second conf one process loaded rendered with the first one's folder, and so
did a boxman a ``run`` task started, which inherits the environment. boxman
now keeps what it set beside them (``BOXMAN_OWN_*``), and a later load
replaces boxman's value, never the user's.

Through ``main()``: ``conf --json`` prints the rendered conf.
"""

from __future__ import annotations

import contextlib
import io
import json
import os

import pytest

from conftest import _run_cli

#: what load_config() sets, and what it keeps of its own beside them
NAMES = ("BOXMAN_CONF_FILE", "BOXMAN_CONF_DIR",
         "BOXMAN_OWN_CONF_FILE", "BOXMAN_OWN_CONF_DIR")
CONF = """\
version: '1.0'
project: {name}
workspace:
  path: {{{{ env("BOXMAN_CONF_DIR") }}}}/ws
clusters:
  c1:
    workdir: {{{{ env("BOXMAN_CONF_DIR") }}}}/ws/c1
    vms:
      vm01: {{}}
"""


@pytest.fixture
def confs(tmp_path, monkeypatch):
    """``a/conf.yml`` and ``b/conf.yml``, each with its workspace under its
    own folder, and the four variables unset (put back after the test)."""
    for name in NAMES:
        # recorded as unset, so what boxman sets is undone after the test
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    paths = {}
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        paths[name] = tmp_path / name / "conf.yml"
        paths[name].write_text(CONF.format(name=name))
    return paths


def _workspace(conf, capsys) -> str:
    """``workspace.path`` as ``boxman --conf <conf> conf --json`` renders it."""
    capsys.readouterr()
    assert _run_cli(["--conf", str(conf), "conf", "--json"]) == 0
    rendered = json.loads(capsys.readouterr().out)["rendered_config"]
    return rendered["workspace"]["path"]


def test_each_conf_one_process_loads_names_its_own_folder(confs, capsys):
    assert _workspace(confs["a"], capsys) == f"{confs['a'].parent}/ws"
    assert _workspace(confs["b"], capsys) == f"{confs['b'].parent}/ws"
    assert os.environ["BOXMAN_CONF_FILE"] == str(confs["b"])


def test_a_boxman_a_task_starts_names_its_own_conf(confs, fake_shell):
    """``boxman --conf a run child``, whose task runs ``boxman --conf b``:
    the child, given the task's environment as a process inherits it,
    renders b with b's folder, not a's."""
    confs["a"].write_text(confs["a"].read_text() + (
        "tasks:\n  child:\n"
        f"    command: boxman --conf {confs['b']} conf --json\n"))
    seen = []

    def child(call):
        """The child process: the task's environment, and its own main()."""
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(call.kwargs["env"])
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                assert _run_cli(["--conf", str(confs["b"]), "conf", "--json"]) == 0
        finally:
            os.environ.clear()
            os.environ.update(saved)
        seen.append(json.loads(out.getvalue())["rendered_config"]
                    ["workspace"]["path"])
        return ""
    fake_shell.on("boxman", does=child)

    assert _run_cli(["--conf", str(confs["a"]), "run", "child"]) == 0

    assert seen == [f"{confs['b'].parent}/ws"]


def test_a_value_the_user_set_stays_for_every_load(confs, capsys, tmp_path,
                                                   monkeypatch):
    mine = tmp_path / "mine"
    monkeypatch.setenv("BOXMAN_CONF_DIR", str(mine))

    assert _workspace(confs["a"], capsys) == f"{mine}/ws"
    assert _workspace(confs["b"], capsys) == f"{mine}/ws"
    assert os.environ["BOXMAN_CONF_FILE"] == str(confs["b"])
