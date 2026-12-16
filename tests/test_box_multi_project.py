"""
``boxes/libvirt-multi-project-cloudinit-ansible``: two projects, provisioned
side by side, and one ansible run from either that reaches the VMs of both,
each over its own project's ssh config.

Each test copies the box under ``tmp_path`` (with ``HOME`` there too, so the
workspaces are) and runs boxman through ``main()`` on a fake host: the
templates are there, and ``provision`` writes the workspace files and defines
the networks, then stops at the VMs, which the fake host does not bring up.
What each project writes, and where, is the point.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

import pytest
import yaml

from conftest import _run_cli

BOX = (Path(__file__).resolve().parents[1]
       / "boxes" / "libvirt-multi-project-cloudinit-ansible")
PROJECTS = ("rocky9", "centos7")
#: the two templates, there on the fake host (the VMs are not); what
#: destroy's in-use scan reads of them, and the VMs it would tear down shut off
TEMPLATES = ("rocky-9.8-minimal-base-template-cloudinit\n"
             "centos-7-minimal-base-template-cloudinit\n")
TEMPLATE_UUIDS = "".join(
    f"{i}1111111-1111-1111-1111-111111111111 {name}\n"
    for i, name in enumerate(TEMPLATES.split()))
DEFINITION = "<domain type='kvm'><name>t</name><devices></devices></domain>\n"
WORKSPACES = "workspaces/boxmandev/libvirt_multi_project_cloudinit_ansible"
#: what boxman sets for a conf's templates, once per process (setdefault):
#: each run below is a process of its own, so it starts without them
CONF_VARS = ("BOXMAN_CONF_DIR", "BOXMAN_CONF_FILE")


@pytest.fixture
def box(tmp_path, monkeypatch, fake_shell):
    """A copy of the box, its two projects' workspaces under ``tmp_path``."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in CONF_VARS:
        # recorded as unset, so what boxman sets is undone after the test
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    fake_shell.on(when=lambda call: True)
    fake_shell.on("virsh", "list", stdout=TEMPLATES)
    fake_shell.on("virsh", "list", "--uuid", stdout=TEMPLATE_UUIDS)
    fake_shell.on("virsh", "domstate", stdout="shut off\n")
    fake_shell.on("virsh", "dumpxml", stdout=DEFINITION)
    (tmp_path / "boxman.yml").write_text("runtime: local\n")
    copy = tmp_path / "box"
    shutil.copytree(BOX, copy)
    return copy


def _cli(box: Path, project: str, *argv: str) -> int:
    """``boxman --conf <project's conf> <argv>``, as a process of its own."""
    for name in CONF_VARS:
        os.environ.pop(name, None)
    return _run_cli(["--boxman-conf", str(box.parent / "boxman.yml"),
                     "--conf", str(box / "projects" / project / "conf.yml"),
                     *argv])


def _ws(box: Path, project: str) -> Path:
    return box.parent / "home" / WORKSPACES / project


def _files(root: Path) -> dict[str, bytes]:
    """Every file under *root* and its content; ``conf.rendered.yml``, which
    every load of a conf writes beside it (git-ignored), left out."""
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.name != "conf.rendered.yml"}


def _errors(captured_logs) -> list[str]:
    return [r.getMessage() for r in captured_logs.records
            if r.levelno >= logging.ERROR]


def _provision_both(box: Path, first: str, captured_logs) -> None:
    """Provision *first*, then the other project, as a user would; each
    ends where the fake host stops (its VMs), after its files and networks."""
    second = PROJECTS[1] if first == PROJECTS[0] else PROJECTS[0]
    _cli(box, first, "provision")
    captured_logs.clear()
    _cli(box, second, "provision")


def _hosts(inventory: Path) -> set[str]:
    return set(yaml.safe_load(inventory.read_text())["all"]["hosts"])


@pytest.mark.parametrize("first", PROJECTS, ids=lambda p: f"{p}-first")
def test_each_project_provisions_beside_the_other(box, captured_logs, first):
    """The second project's provision writes nothing of the first's and
    nothing in the box, and its networks are not refused for the first's."""
    second = PROJECTS[1] if first == PROJECTS[0] else PROJECTS[0]
    box_files = _files(box)
    _cli(box, first, "provision")
    first_files = _files(_ws(box, first))
    captured_logs.clear()

    _cli(box, second, "provision")

    assert not [e for e in _errors(captured_logs) if "network" in e]
    assert _files(_ws(box, first)) == first_files
    assert _files(box) == box_files
    inventories = {p: _ws(box, p) / "inventory" / "01-hosts.yml"
                   for p in PROJECTS}
    assert _hosts(inventories["rocky9"]) == {"rocky9_node01", "rocky9_node02"}
    assert _hosts(inventories["centos7"]) == {"centos7_node01",
                                              "centos7_node02"}


@pytest.mark.parametrize("project", PROJECTS)
def test_one_ansible_run_reaches_both_projects(box, captured_logs,
                                               fake_shell, project):
    """``run ping`` and ``run site`` with either project's conf: ansible
    reads both projects' inventories and reaches each host through the
    project's own ssh config, which ``ssh_config.both`` includes."""
    _provision_both(box, "rocky9", captured_logs)
    ws = _ws(box, project)
    fake_shell.calls.clear()

    assert _cli(box, project, "run", "ping") == 0
    assert _cli(box, project, "run", "site") == 0

    ping, site = [call for call in fake_shell.calls
                  if "ansible.builtin.ping" in call.command
                  or "ansible-playbook" in call.command]
    inventories = " ".join(f"-i ~/{WORKSPACES}/{p}/inventory" for p in PROJECTS)
    assert ping.command == (
        f'ANSIBLE_SSH_ARGS="-F ssh_config.both" ansible all {inventories} '
        f'-m ansible.builtin.ping')
    playbook = box / "ansible" / "site.yml"
    assert site.command == (
        f'ANSIBLE_SSH_ARGS="-F ssh_config.both" ansible-playbook {inventories} '
        f'--become {box}/projects/{project}/../../ansible/site.yml --')
    assert playbook.is_file()
    for call in (ping, site):
        assert call.kwargs["cwd"] == str(ws)
    both = (ws / "ssh_config.both").read_text()
    for p in PROJECTS:
        assert f"Include ~/{WORKSPACES}/{p}/ssh_config\n" in both


@pytest.mark.parametrize("teardown", [["deprovision", "--cleanup"],
                                      ["destroy", "-y"]], ids=" ".join)
@pytest.mark.parametrize("project", PROJECTS)
def test_tearing_one_down_leaves_the_other(box, captured_logs, project,
                                           teardown):
    """The other project's files, and the box, are as they were."""
    _provision_both(box, "rocky9", captured_logs)
    other = PROJECTS[1] if project == PROJECTS[0] else PROJECTS[0]
    other_files = _files(_ws(box, other))
    box_files = _files(box)

    assert _cli(box, project, *teardown) == 0

    assert _files(_ws(box, other)) == other_files
    assert _files(box) == box_files
    assert not (_ws(box, project) / "env.sh").exists()
