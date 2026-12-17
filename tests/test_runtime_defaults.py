"""
What differs between runtimes beyond how a command is wrapped, as the
runtimes declare it: two facts, and the hook that scopes a runtime to one
project.

Callers ask these instead of testing which runtime they hold. The base
class answers for a runtime that runs commands on this host; the docker
runtime answers for itself.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

import pytest

from boxman.runtime import RUNTIMES, shares_host_filesystem
from boxman.runtime.base import RuntimeBase
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.runtime.local import LocalRuntime


class _Minimal(RuntimeBase):
    """A runtime that says only what it must."""

    @property
    def name(self) -> str:
        return "minimal"

    def wrap_command(self, command: str,
                     pass_env: Sequence[str] | None = None) -> str:
        return command


# ---------------------------------------------------------------------------
# The two facts
# ---------------------------------------------------------------------------

class TestTheFacts:

    @pytest.mark.parametrize("runtime, shares_files, is_root", [
        (_Minimal, True, False),
        (LocalRuntime, True, False),
        (DockerComposeRuntime, False, True),
    ], ids=["a-runtime-that-says-nothing", "local", "docker-compose"])
    def test_of_each_runtime(self, runtime, shares_files, is_root):
        assert runtime.shares_host_filesystem is shares_files
        assert runtime.runs_as_root is is_root
        # the same on one that has been built
        assert runtime().shares_host_filesystem is shares_files
        assert runtime().runs_as_root is is_root

    @pytest.mark.parametrize("name", list(RUNTIMES))
    def test_the_registry_answers_as_the_runtime_does(self, name):
        spec = RUNTIMES[name]
        assert spec.shares_host_filesystem is spec.factory.shares_host_filesystem
        assert spec.runs_as_root is spec.factory.runs_as_root


class TestSharingThisHostsFilesByName:
    """For code that has the runtime's name and not the runtime."""

    @pytest.mark.parametrize("name, shares_files", [
        ("local", True),
        ("docker-compose", False),
        ("docker", False),
    ])
    def test_a_runtimes_name_or_alias_answers_for_it(self, name, shares_files):
        assert shares_host_filesystem(name) is shares_files

    @pytest.mark.parametrize("name", ["remote", "Local", "", None],
                             ids=["unknown", "other-case", "empty", "None"])
    def test_a_name_no_runtime_goes_by_is_not_taken_for_the_local_one(
            self, name):
        assert shares_host_filesystem(name) is False


# ---------------------------------------------------------------------------
# Scoping a runtime to one project
# ---------------------------------------------------------------------------

class TestBindProjectByDefault:

    @pytest.mark.parametrize("runtime", [_Minimal, LocalRuntime],
                             ids=["a-runtime-that-says-nothing", "local"])
    def test_does_nothing(self, runtime):
        """Not even with its arguments: the local runtime is bound for a
        command that has no conf.yml to name."""
        built = runtime(config={"x": 1})
        before = dict(vars(built))
        assert built.bind_project(
            "/no/such/dir/conf.yml", {"project": "demo"},
            allow_recreate=True) is None
        assert built.bind_project(None, None) is None
        assert vars(built) == before == {"config": {"x": 1}}


class TestBindProjectOnTheDockerRuntime:

    def test_takes_the_directory_of_the_conf_and_the_projects_name(
            self, tmp_path):
        runtime = DockerComposeRuntime()
        runtime.bind_project(str(tmp_path / "box" / "conf.yml"),
                             {"project": "demo", "clusters": {}})
        assert runtime.project_dir == str(tmp_path / "box")
        assert runtime.project_name == "demo"

    def test_a_relative_conf_is_taken_from_where_boxman_runs(
            self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        runtime = DockerComposeRuntime()
        runtime.bind_project("conf.yml", {"project": "demo"})
        assert runtime.project_dir == str(tmp_path)
        runtime.bind_project(os.path.join("box", "conf.yml"), {"project": "demo"})
        assert runtime.project_dir == str(tmp_path / "box")

    @pytest.mark.parametrize("config", [None, {}, {"clusters": {}}],
                             ids=["no-config", "empty", "no-project"])
    def test_a_config_without_a_project_leaves_the_name_as_it_was(
            self, tmp_path, config):
        runtime = DockerComposeRuntime(config={"project_name": "from-boxman-yml"})
        runtime.bind_project(str(tmp_path / "conf.yml"), config)
        assert runtime.project_dir == str(tmp_path)
        assert runtime.project_name == "from-boxman-yml"

    def test_a_project_named_none_is_still_what_the_config_says(self, tmp_path):
        runtime = DockerComposeRuntime(config={"project_name": "from-boxman-yml"})
        runtime.bind_project(str(tmp_path / "conf.yml"), {"project": None})
        assert runtime.project_name is None

    @pytest.mark.parametrize("configured", [False, True])
    def test_recreating_is_left_as_configured_unless_the_caller_says(
            self, tmp_path, configured):
        runtime = DockerComposeRuntime(config={"allow_recreate": configured})
        runtime.bind_project(str(tmp_path / "conf.yml"), {"project": "demo"})
        assert runtime.allow_recreate is configured
        runtime.bind_project(str(tmp_path / "conf.yml"), {"project": "demo"},
                             allow_recreate=not configured)
        assert runtime.allow_recreate is (not configured)

    def test_it_sets_nothing_else(self, tmp_path):
        runtime = DockerComposeRuntime()
        before = dict(vars(runtime))
        runtime.bind_project(str(tmp_path / "conf.yml"), {"project": "demo"},
                             allow_recreate=True)
        changed = {key for key, value in vars(runtime).items()
                   if before.get(key, object()) != value}
        assert changed == {"project_dir", "_project_name", "allow_recreate"}
