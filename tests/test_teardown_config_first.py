"""
What a teardown refuses of the config, it refuses before anything is torn
down, through ``main()``.

A teardown looks in every ``memory_snapshot_dir`` and ``disk_snapshot_dir``
for what the VMs' snapshots left there. It read the keys as it came to the
first VM, so one it could not use (a relative path, no path at all) ended it
in the middle: a ``memory_snapshot_dir`` with the VM undefined and its disks
left, a ``disk_snapshot_dir`` with the VM running and its network gone.
``destroy`` met a cluster with no ``workdir`` there too. Each is now one line,
exit 2, with everything as it was.

A directory the docker runtime's container does not see is no reason to
refuse a teardown: ``snapshot take`` refuses it, so no VM there has a snapshot
in it. It ended the teardown in the same place. Now the teardown does not
look there, says so once, and goes on.
"""

from __future__ import annotations

import logging

import pytest

from boxman.runtime.docker_compose import DockerComposeRuntime
from test_cli_error_paths import COMPOSE_ONLY
from test_network_config_first import GOOD, TEMPLATE, Lab, lab  # noqa: F401
from test_workspace_user_files import DEFINITION, DOMAIN

pytestmark = pytest.mark.unit

#: the verbs that tear a project down
TEARDOWNS = {"deprovision": ["deprovision"], "destroy": ["destroy", "-y"]}
KEYS = ("memory_snapshot_dir", "disk_snapshot_dir")
#: a snapshot directory as the conf has it, and what is said of it
UNUSABLE = {
    "relative": ("snapshots/web", "must be an absolute path (or start with "
                                  "~), not 'snapshots/web'"),
    "a-number": ("7", "must be a directory path, not 7"),
    "empty": ("''", "must be a directory path, not ''"),
}


@pytest.fixture
def starts(monkeypatch) -> list[str]:
    """The docker runtime's start, recorded and never done."""
    started: list[str] = []
    monkeypatch.setattr(DockerComposeRuntime, "ensure_ready",
                        lambda runtime: started.append(runtime.container_name))
    return started


@pytest.fixture
def log_file(tmp_path):
    """All that is logged, as lines of a file: each VM is torn down in a
    process of its own, whose records `captured_logs` does not get."""
    path = tmp_path / "all.log"
    handler = logging.FileHandler(path)
    logger = logging.getLogger("boxman")
    logger.addHandler(handler)
    yield path
    logger.removeHandler(handler)
    handler.close()


def _up(lab: Lab, starts: list[str], runtime: str) -> None:  # noqa: F811
    """The project, up under *runtime*, as it is then. The template is not
    the project's, so destroy reads which files it uses."""
    lab.shell.on("virsh", "dumpxml", TEMPLATE, stdout=DEFINITION)
    lab.write(GOOD)
    assert lab.boxman("--runtime", runtime, "up") == 0, lab.errors()
    assert lab.host.state()["domains"][DOMAIN] == "running"
    starts.clear()


def _set(lab: Lab, key: str, value: str) -> None:  # noqa: F811
    """*key* of the cluster, edited into the conf since."""
    text = lab.conf.read_text()
    line = f"    base_image: {TEMPLATE}\n"
    assert text.count(line) == 1
    lab.conf.write_text(text.replace(line, f"{line}    {key}: {value}\n"))


def _assert_untouched(lab: Lab, state: dict) -> None:  # noqa: F811
    assert lab.shell.calls == []
    assert lab.host.state() == state
    assert (lab.ws / "c1").is_dir()
    assert lab.registered()


@pytest.mark.parametrize("runtime", ["local", "docker"])
@pytest.mark.parametrize("verb", sorted(TEARDOWNS))
class TestATeardownRefusesBeforeItTearsDown:

    @pytest.mark.parametrize("key", KEYS)
    @pytest.mark.parametrize("value", sorted(UNUSABLE))
    def test_a_snapshot_directory_it_cannot_use(
            self, lab, starts, runtime, verb, key, value):  # noqa: F811
        _up(lab, starts, runtime)
        _set(lab, key, UNUSABLE[value][0])
        state = lab.host.state()

        assert lab.boxman("--runtime", runtime, *TEARDOWNS[verb]) == 2

        assert lab.errors() == [f"clusters.c1.{key} {UNUSABLE[value][1]}"]
        assert starts == []
        _assert_untouched(lab, state)

    def test_a_cluster_with_no_workdir(self, lab, starts, runtime,  # noqa: F811
                                       verb):
        """deprovision refused it already; destroy took the networks down,
        and left the VM on them running, for a ``KeyError: 'workdir'``."""
        _up(lab, starts, runtime)
        text = lab.conf.read_text()
        for line in (f"workspace:\n  path: {lab.ws}\n",
                     f"    workdir: {lab.ws}/c1\n"):
            assert text.count(line) == 1
            text = text.replace(line, "")
        lab.conf.write_text(text)
        state = lab.host.state()

        assert lab.boxman("--runtime", runtime, *TEARDOWNS[verb]) == 2

        assert lab.errors() == [
            "clusters.c1 has no workdir: set its workdir, or workspace.path "
            "for one under it"]
        assert starts == []
        _assert_untouched(lab, state)


@pytest.mark.parametrize("keys", [("memory_snapshot_dir",),
                                  ("disk_snapshot_dir",), KEYS],
                         ids=["memory", "disk", "both"])
@pytest.mark.parametrize("verb", sorted(TEARDOWNS))
class TestADirectoryTheContainerDoesNotSee:

    def test_is_not_looked_in(self, lab, starts, tmp_path, log_file,  # noqa: F811
                              verb, keys):
        """The teardown goes to its end, and what is in the directory stays:
        named as this VM's, it is another's -- the same project's under the
        local runtime, say. No other line names it either: one of a memory
        image left there says to remove it by hand."""
        _up(lab, starts, "docker")
        theirs = tmp_path / "snapshots"
        theirs.mkdir()
        files = {theirs / f"{DOMAIN}_snapshot_s1.raw": "memory",
                 theirs / f"{DOMAIN}.s1": "overlay"}
        for path, text in files.items():
            path.write_text(text)
        for key in keys:
            _set(lab, key, str(theirs))

        assert lab.boxman("--runtime", "docker", *TEARDOWNS[verb]) == 0

        assert lab.errors() == []
        assert DOMAIN not in lab.host.state()["domains"]
        assert lab.host.state()["networks"] == []
        assert not lab.registered()
        assert {path: path.read_text() for path in files} == files
        assert [line for line in log_file.read_text().splitlines()
                if str(theirs) in line] == [
            f"clusters.c1.{key}: not looking in {theirs}, which the libvirt "
            f"container of the 'docker' runtime does not see: no VM there "
            f"has a snapshot in it" for key in keys]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("verb", sorted(TEARDOWNS))
def test_a_docker_compose_clusters_key_stops_no_teardown(
        lab, tmp_path, verb, key):  # noqa: F811
    """Its snapshots are images: `up` refuses the key there, and a teardown
    has nothing to look for, whatever it says."""
    ws = tmp_path / "boxes"
    lab.shell.on("virsh", "dumpxml", TEMPLATE, stdout=DEFINITION)
    lab.conf.write_text(COMPOSE_ONLY.format(ws=ws))
    assert lab.boxman("up") == 0, lab.errors()
    lab.conf.write_text(COMPOSE_ONLY.format(ws=ws).replace(
        "    boxes:\n", f"    {key}: snapshots/web\n    boxes:\n"))

    assert lab.boxman("up") == 2
    assert lab.errors() == [
        f"clusters.c1.{key}: a docker-compose cluster takes no {key} — its "
        f"snapshots are container images"]
    assert lab.boxman(*TEARDOWNS[verb]) == 0, lab.errors()

    assert [call for call in lab.shell.calls
            if "compose" in call.argv and "down" in call.argv]


@pytest.mark.parametrize("key", KEYS)
def test_a_directory_the_local_runtime_sees_is_named_by_no_warning(
        lab, starts, tmp_path, key):  # noqa: F811
    _up(lab, starts, "local")
    _set(lab, key, str(tmp_path / "snapshots"))

    assert lab.boxman("deprovision") == 0, lab.errors()

    assert not [r for r in lab.logs.records if "not looking in" in r.getMessage()]
    assert not lab.registered()
