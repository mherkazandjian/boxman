"""
A name the config gives is a string. YAML reads one written ``1``, ``1.5``,
``yes``, ``off``, ``~`` or a date as a number, a boolean, nothing or a date,
and boxman made each into a name where it used it:

* a cluster's, a VM's or a box's name: ``ps`` ended in a ``TypeError``
  traceback ("object of type 'int' has no len()"), and ``yes``, ``off`` or
  ``~`` named the VMs, the compose projects and the commands that act on
  them ``True``, ``False`` or ``None``;
* a provider's: ``ps`` ended in the same traceback, and ``yes`` was an
  unknown provider called ``True``;
* a template's key or its ``name:``: ``up`` and ``create-templates`` ended
  in a ``TypeError`` traceback ("join() argument must be str ...");
* a task's: ``run --list`` and ``run <task>`` ended in a ``TypeError``
  traceback;
* an ISO's: no ``cdroms:`` entry could name it;
* a containerlab node's: ``netlab ssh`` could not name it;
* a ``files:`` key, under ``workspace`` or a cluster: every verb that reads
  it, ``conf`` included, ended in a ``TypeError`` traceback;
* the project's: a project named ``1`` was registered as ``'1'``, so the
  next ``up`` did not find it there and provisioned it again; ``yes`` named
  it ``True``, and a date ended ``up`` in a traceback.

Each is refused as the config is loaded, on every verb that loads it: one
line naming the block and the key, exit 2, nothing run. In quotes, each is a
name like any other. A network's name is the network checks' (#358's and
the network config's own).

Each runs through ``main()``; every command boxman runs succeeds and prints
nothing.
"""

from __future__ import annotations

import logging
import time

import pytest
import yaml

from conftest import _run_cli

#: how YAML reads each spelling, as the line says it
SPELLINGS = {
    "1": "a number (1)",
    "1.5": "a number (1.5)",
    "yes": "a boolean (true)",
    "off": "a boolean (false)",
    "~": "nothing (null)",
    "2024-01-01": "a date (2024-01-01)",
}
KEY = "__KEY__"


def _libvirt(ws: str) -> dict:
    return {
        "project": "names",
        "workspace": {"path": ws},
        "provider": {"libvirt": {"use_sudo": False}},
        "tasks": {"hello": {"command": "echo hi"}},
        "clusters": {"c1": {
            "workdir": f"{ws}/c1", "base_image": "some-template",
            "admin_user": "admin", "admin_pass": "secret",
            "admin_key_name": "id_ed25519_boxman", "ssh_config": "ssh_config",
            "networks": {"mgmt": {"network": "10.77.0.0/24"}},
            "vms": {"vm01": {"hostname": "vm01", "network_adapters": [
                {"name": "adapter_1", "network_source": "mgmt"}]}}}},
    }


def _compose(ws: str) -> dict:
    return {
        "version": "2.0", "project": "names",
        "workspace": {"path": ws},
        "clusters": {"web": {"provider": "docker-compose",
                             "workdir": f"{ws}/web",
                             "boxes": {"app": {"image": "nginx:1"}}}},
    }


def _project(block: str, ws: str) -> dict:
    """The project with *block*'s name written as :data:`KEY`."""
    if block in ("compose cluster", "box"):
        data = _compose(ws)
        if block == "compose cluster":
            data["clusters"] = {KEY: data["clusters"]["web"]}
        else:
            data["clusters"]["web"]["boxes"] = {
                KEY: data["clusters"]["web"]["boxes"]["app"]}
        return data
    data = _libvirt(ws)
    c1 = data["clusters"]["c1"]
    if block == "cluster":
        data["clusters"] = {KEY: c1}
    elif block == "vm":
        c1["vms"] = {KEY: c1["vms"]["vm01"]}
    elif block == "vm under boxes":
        data["version"] = "2.0"
        c1["boxes"] = {KEY: c1.pop("vms")["vm01"]}
    elif block == "template":
        data["templates"] = {KEY: {"image": "file:///images/base.qcow2"}}
    elif block == "template's name":
        data["templates"] = {"tpl": {"name": KEY,
                                     "image": "file:///images/base.qcow2"}}
    elif block == "task":
        data["tasks"] = {KEY: data["tasks"]["hello"]}
    elif block == "iso":
        data["isos"] = {KEY: {"uri": "file:///images/installer.iso"}}
    elif block == "provider":
        data["provider"] = {KEY: {"use_sudo": False}}
    elif block == "node":
        data["containerlab"] = {"enabled": True, "lab_name": "lab1",
                                "topology": {"nodes": {KEY: {"kind": "linux"}}}}
    elif block == "file":
        data["workspace"]["files"] = {KEY: "hello\n"}
    elif block == "cluster's file":
        c1["files"] = {KEY: "hello\n"}
    elif block == "project":
        data["project"] = KEY
    else:
        raise AssertionError(block)
    return data


#: block -> the line's start, and what the name is
SAID = {
    "cluster": ("clusters has a key that is", "a cluster's name"),
    "compose cluster": ("clusters has a key that is", "a cluster's name"),
    "vm": ("clusters.c1.vms has a key that is", "a VM's name"),
    "vm under boxes": ("clusters.c1.boxes has a key that is", "a box's name"),
    "box": ("clusters.web.boxes has a key that is", "a box's name"),
    "template": ("templates has a key that is", "a template's name"),
    "template's name": ("templates.tpl.name is", "a template's name"),
    "task": ("tasks has a key that is", "a task's name"),
    "iso": ("isos has a key that is", "an ISO's name"),
    "provider": ("provider has a key that is", "a provider's name"),
    "node": ("containerlab.topology.nodes has a key that is", "a node's name"),
    "file": ("workspace.files has a key that is", "a file's path"),
    "cluster's file": ("clusters.c1.files has a key that is", "a file's path"),
    "project": ("project is", "a project's name"),
}
#: ``project: ~`` is the project named by nothing: the setup says so
CASES = [(block, spelling) for block in SAID for spelling in SPELLINGS
         if (block, spelling) != ("project", "~")]
#: the verbs each block was met on, and any loading the config refuses it on
VERBS = {
    "cluster": [["ps"], ["up"], ["update", "-y"], ["destroy", "-y"],
                ["snapshot", "list"], ["control", "start"], ["down"]],
    "compose cluster": [["ps"], ["up"], ["destroy", "-y"], ["down"]],
    "vm": [["ps"], ["up"], ["update", "-y"], ["destroy", "-y"],
           ["snapshot", "list"], ["control", "start"], ["down"]],
    "vm under boxes": [["up"], ["control", "start"]],
    "box": [["ps"], ["up"], ["destroy", "-y"]],
    "template": [["up"], ["create-templates"]],
    "template's name": [["up"], ["create-templates"]],
    "task": [["run", "--list"], ["run", "1"]],
    "iso": [["up"]],
    "provider": [["ps"], ["up"]],
    "node": [["up"], ["netlab", "deploy"], ["netlab", "ssh", "1"]],
    "file": [["up"], ["destroy", "-y"], ["ssh"]],
    "cluster's file": [["up"], ["destroy", "-y"]],
    "project": [["ps"], ["up"], ["destroy", "-y"]],
}
VERB_CASES = [(block, verb) for block, verbs in VERBS.items()
              for verb in [["conf"], *verbs]]


@pytest.fixture
def boxman(tmp_path, monkeypatch, fake_shell):
    """Run ``boxman <argv>`` on the project with *block*'s name written as
    *written*; its exit status."""
    fake_shell.on(when=lambda call: True)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.delenv("GATEWAYHOST", raising=False)
    monkeypatch.chdir(tmp_path)
    app = tmp_path / "boxman.yml"
    app.write_text("runtime: local\n")

    def run(block: str, written: str, argv: list[str]) -> int:
        conf = tmp_path / "conf.yml"
        conf.write_text(yaml.safe_dump(_project(block, str(tmp_path / "ws")),
                                       sort_keys=False).replace(KEY, written))
        return _run_cli(["--conf", str(conf), "--boxman-conf", str(app), *argv])
    return run


def _errors(captured_logs) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno >= logging.ERROR]


def _line(block: str, spelling: str) -> str:
    start, name = SAID[block]
    return (f"{start} {SPELLINGS[spelling]}; {name} must be a string: put it "
            f"in quotes")


@pytest.mark.parametrize("block, spelling", CASES,
                         ids=[f"{block}-{spelling}".replace(" ", "-")
                              for block, spelling in CASES])
def test_a_name_that_is_no_string_is_refused(boxman, fake_shell, captured_logs,
                                              block, spelling):
    assert boxman(block, spelling, ["conf"]) == 2

    assert _errors(captured_logs) == [_line(block, spelling)]
    assert fake_shell.calls == []


@pytest.mark.parametrize("block, verb", VERB_CASES,
                         ids=[f"{block}-{' '.join(verb)}".replace(" ", "-")
                              for block, verb in VERB_CASES])
def test_on_every_verb_before_anything_runs(boxman, fake_shell, captured_logs,
                                            tmp_path, block, verb):
    assert boxman(block, "1", verb) == 2

    assert _errors(captured_logs) == [_line(block, "1")]
    assert fake_shell.calls == []
    assert not (tmp_path / "ws").exists()


@pytest.mark.parametrize("block, spelling", CASES,
                         ids=[f"{block}-{spelling}".replace(" ", "-")
                              for block, spelling in CASES])
def test_in_quotes_it_is_a_name(boxman, captured_logs, block, spelling):
    assert boxman(block, f"'{spelling}'", ["conf"]) == 0

    assert _errors(captured_logs) == []


def test_a_name_in_quotes_names_the_vm(boxman, fake_shell):
    """``'yes'`` is the VM's name as written: its domain is ``..._yes``, where
    ``yes`` made it ``..._True``."""
    boxman("vm", "'yes'", ["control", "start"])

    assert fake_shell.runs("virsh", "domstate")[0].argv[-1] == (
        "bprj__names__bprj_c1_yes")
