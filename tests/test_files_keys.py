"""
A ``files:`` key is a path under its root, ``workspace.path`` or the
cluster's ``workdir``. ``provision`` and ``up`` refuse one that is not, in one
line and before anything is made; boxman's own keys, and an override of one,
are exempt; ``deprovision`` and ``destroy`` are unchanged. Through ``main()``,
on the fake host of ``test_workspace_user_files.py``.
"""
import os

import pytest

from test_workspace_user_files import _errors, project  # noqa: F401 - a fixture

RULE = "a files: key is relative to it, with no ~, $ or .. out of it"
EXTRA = "      extra.txt: |\n        from conf\n"

#: keys refused, as written (``{tmp}``: the test's directory)
REFUSED = ["~/x", "~root/x", "~nosuchuser/x", "$HOME/x", "${env:HOME}/x",
           "{tmp}/out/x", "../x", "a/../../x", '{{ env("HOME") }}/x']
#: keys allowed, as written, and where each is (``{root}``: its root)
ALLOWED = {"x": "{root}/x", "sub/x": "{root}/sub/x", "a/../b": "{root}/b",
           "{root}/inside/x": "{root}/inside/x"}


def _root(proj, where):
    return proj.ws if where == "workspace" else proj.ws / "c1"


def _with_key(proj, where, key, body="mine"):
    """The conf, with *key* (``{tmp}``, ``{root}`` filled in) in *where*'s
    ``files:``; the key as boxman reads it, rendered."""
    key = (key.replace("{tmp}", str(proj.tmp))
           .replace("{root}", str(_root(proj, where))))
    if where == "workspace":
        proj.write(f"  files:\n    '{key}': |\n      {body}\n")
    else:
        text = proj.conf.read_text()
        proj.conf.write_text(
            text.replace(EXTRA, f"      '{key}': |\n        {body}\n"))
    return key.replace('{{ env("HOME") }}', os.environ["HOME"])


def _refusal(proj, where, key):
    owner = ("workspace.files", "workspace.path") if where == "workspace" else (
        "clusters.c1.files", "the cluster's workdir")
    return (f"{owner[0]}: {key!r} is not a path under {owner[1]} "
            f"({_root(proj, where)}): {RULE}")


def _target(proj, where, key):
    """Where boxman before this check wrote *key*."""
    return os.path.normpath(os.path.expanduser(
        os.path.join(_root(proj, where), key)))


@pytest.mark.parametrize("where", ["workspace", "cluster"])
@pytest.mark.parametrize("key", REFUSED)
class TestRefused:

    def test_at_provision(self, project, captured_logs, where, key):  # noqa: F811
        key = _with_key(project, where, key)

        assert project.cli("provision") == 2

        assert _errors(captured_logs) == [_refusal(project, where, key)]
        assert project.shell.calls == []
        assert not project.ws.exists()
        assert not os.path.exists(_target(project, where, key))
        assert project.host.state()["domains"] == {}

    def test_at_up_on_a_project_there(
            self, project, captured_logs, where, key):  # noqa: F811
        project.provisioned()
        os.remove(project.ws / "env.sh")
        key = _with_key(project, where, key)
        project.shell.calls.clear()
        captured_logs.clear()

        assert project.cli("up") == 2

        assert _errors(captured_logs) == [_refusal(project, where, key)]
        assert project.shell.calls == []
        assert not (project.ws / "env.sh").exists()
        assert not os.path.exists(_target(project, where, key))


@pytest.mark.parametrize("where", ["workspace", "cluster"])
@pytest.mark.parametrize("key", REFUSED)
def test_update_refuses_a_key_not_under_its_root(
        project, captured_logs, where, key):  # noqa: F811
    """update writes no files:, but it makes the VMs provision and up
    would refuse to: no VM made, no command run."""
    key = _with_key(project, where, key)

    assert project.cli("update", "-y") == 2

    assert _errors(captured_logs) == [_refusal(project, where, key)]
    assert project.shell.calls == []
    assert project.host.state()["domains"] == {}


@pytest.mark.parametrize("where", ["workspace", "cluster"])
@pytest.mark.parametrize("key", ALLOWED)
def test_update_with_allowed_keys(project, where, key):  # noqa: F811
    """Not refused: update makes the VM, as it did."""
    _with_key(project, where, key)

    assert project.cli("update", "-y") == 0

    assert list(project.host.state()["domains"]) != []


@pytest.mark.parametrize("where", ["workspace", "cluster"])
@pytest.mark.parametrize("key", ALLOWED)
def test_allowed_keys_are_written(project, where, key):  # noqa: F811
    _with_key(project, where, key)

    assert project.cli("provision") == 0

    path = ALLOWED[key].replace("{root}", str(_root(project, where)))
    with open(path) as f:
        assert f.read() == "mine\n"


@pytest.mark.parametrize("override", [False, True])
def test_an_absolute_workspace_inventory_and_its_override(project, override):  # noqa: F811
    project.write(f"  inventory: {project.tmp}/inv\n" + (
        f"  files:\n    '{project.tmp}/inv/01-hosts.yml': |\n      mine\n"
        if override else ""))

    assert project.cli("provision") == 0

    text = (project.tmp / "inv" / "01-hosts.yml").read_text()
    assert (text == "mine\n") if override else ("vm01" in text)


@pytest.mark.parametrize("override", [False, True])
def test_a_cluster_inventory_out_of_its_workdir_and_its_override(
        project, override):  # noqa: F811
    text = project.conf.read_text().replace(
        "    ssh_config: ssh_config\n",
        "    ssh_config: ssh_config\n    inventory: ../shared\n")
    if override:
        text = text.replace(
            EXTRA, "      '../shared/01-hosts.yml': |\n        mine\n")
    project.conf.write_text(text)

    assert project.cli("provision") == 0

    text = (project.ws / "shared" / "01-hosts.yml").read_text()
    assert (text == "mine\n") if override else ("vm01" in text)


@pytest.mark.parametrize("verb", [["deprovision", "--cleanup"],
                                  ["destroy", "-y"]])
def test_teardown_with_a_refused_key(project, verb):  # noqa: F811
    """A project an earlier boxman provisioned with a key outside its
    workdir: the file it wrote there goes, as before."""
    project.provisioned()
    outside = project.tmp / "out" / "x"
    _with_key(project, "cluster", str(outside))
    outside.parent.mkdir()
    outside.write_text("mine\n")

    assert project.cli(*verb) == 0

    assert not outside.exists()
    assert outside.parent.is_dir()
    assert project.host.state()["domains"] == {}


def _no_workspace_path(proj):
    proj.conf.write_text(proj.conf.read_text().replace(
        f"  path: {proj.ws}\n", ""))


@pytest.mark.parametrize("verb", ["provision", "up", "update"])
def test_workspace_files_with_no_workspace_path(project, captured_logs,  # noqa: F811
                                                verb):
    """Written nowhere, and said nowhere: refused."""
    project.write("  files:\n    mine.txt: |\n      mine\n")
    _no_workspace_path(project)
    if verb == "up":
        project.provisioned()
        project.shell.calls.clear()
        captured_logs.clear()

    assert project.cli(*([verb, "-y"] if verb == "update" else [verb])) == 2

    assert _errors(captured_logs) == [
        "workspace.files: 'mine.txt' needs workspace.path, the folder it is "
        "written under: set one"]
    assert project.shell.calls == []


def test_no_workspace_path_and_only_boxmans_own_files(project,  # noqa: F811
                                                      captured_logs):
    """The env file, ansible.cfg and inventory boxman adds are not the
    user's: a project with no workspace.path goes on as before. Its
    workspace: block has a key of its own, so it stays, and boxman's keys
    are added to its files:."""
    project.write("  extra_env_files: []\n")
    _no_workspace_path(project)

    project.cli("provision")

    assert not any("workspace.files" in e for e in _errors(captured_logs))
    assert list(project.host.state()["domains"]) != []


@pytest.mark.parametrize("files", [True, False])
@pytest.mark.parametrize("verb", [["provision"], ["up"], ["update", "-y"]])
def test_a_cluster_with_no_workdir(project, captured_logs, verb,  # noqa: F811
                                   files):
    """No workdir and no workspace.path: one line naming the cluster, not
    a KeyError from wherever the workdir was first asked for."""
    text = project.conf.read_text().replace(f"  path: {project.ws}\n", "")
    text = text.replace(f"    workdir: {project.ws}/c1\n", "")
    project.conf.write_text(text if files else text.replace(
        "    files:\n" + EXTRA, ""))

    assert project.cli(*verb) == 2

    assert _errors(captured_logs) == [
        "clusters.c1 has no workdir: set its workdir, or workspace.path for "
        "one under it"]
    assert project.shell.calls == []


def test_a_cluster_ssh_config_with_a_tilde(project):  # noqa: F811
    """A named key, written and removed where the env loader reads it:
    ~ expanded, not a folder named ~ in the workspace."""
    project.conf.write_text(project.conf.read_text().replace(
        "    ssh_config: ssh_config\n", "    ssh_config: ~/sc\n"))
    home_sc = os.path.join(os.environ["HOME"], "sc")

    assert project.cli("provision") == 0

    assert os.path.isfile(home_sc)
    assert not (project.ws / "~").exists()
    project.host.run_the_vm()
    assert project.task_env()["SSH_CONFIG"] == home_sc
    assert project.cli("deprovision", "--cleanup") == 0
    assert not os.path.exists(home_sc)
    assert os.path.isdir(os.environ["HOME"])


@pytest.mark.parametrize("where", ["workspace", "cluster"])
def test_an_override_spelled_otherwise(project, where):  # noqa: F811
    """./inventory/01-hosts.yml is the file boxman generates: the user's
    wins, as with the plain spelling, and boxman's is not written over it."""
    _with_key(project, where, "./inventory/01-hosts.yml")

    assert project.cli("provision") == 0

    inventory = _root(project, where) / "inventory" / "01-hosts.yml"
    assert inventory.read_text() == "mine\n"
