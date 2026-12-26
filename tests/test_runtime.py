"""
Tests for boxman.runtime – runtime factory, wrapping, and config injection.
"""

import os
import shlex
import stat
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from boxman.exceptions import BoxmanError, ConfigError, ProvisionError
from boxman.runtime import create_runtime
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.runtime.local import LocalRuntime
from boxman.utils.shell import ENGLISH
from conftest import german_host_env, german_virsh, net_info
from test_ssh_access import DOCKER_DIR, _entrypoint_function, needs_bash


class TestCreateRuntime:

    def test_local(self):
        rt = create_runtime("local")
        assert isinstance(rt, LocalRuntime)
        assert rt.name == "local"

    def test_docker_compose(self):
        rt = create_runtime("docker")
        assert isinstance(rt, DockerComposeRuntime)
        assert rt.name == "docker-compose"

    def test_unknown_raises(self):
        with pytest.raises(ConfigError, match="unknown runtime"):
            create_runtime("aws-magic")

    def test_unknown_raises_boxman_error(self):
        """app.py maps BoxmanError → log.error + exit 2 (no traceback)."""
        with pytest.raises(BoxmanError):
            create_runtime("aws-magic")


class TestLocalRuntime:

    def test_wrap_command_is_noop(self):
        rt = LocalRuntime()
        cmd = "virsh list --all"
        assert rt.wrap_command(cmd) == cmd

    def test_inject_sets_runtime_key(self):
        rt = LocalRuntime()
        cfg = rt.inject_into_provider_config({"uri": "qemu:///system"})
        assert cfg["runtime"] == "local"
        assert cfg["uri"] == "qemu:///system"

    def test_ensure_ready_is_noop(self):
        rt = LocalRuntime()
        rt.ensure_ready()  # should not raise


def _docker_cmd_dispatch(runtime, running: bool = True,
                         persisted: bool = True, guests: int = 0,
                         exists: bool = True):
    """A ``invoke.run`` stand-in that answers by command rather than by call
    order.

    Positional ``side_effect`` lists broke whenever ``ensure_ready()``
    gained or lost a shell-out — which it did when the bind-dir check moved
    from ``test -d`` to reading the container's mount table (#164 FBN-17),
    and again when it grew a container-state query and a guest probe
    (#164 FB-2). Dispatching on the command keeps these tests about the
    behaviour they name.

    The mount table is synthesised from the runtime's own bind dirs, so the
    "already running" path is exercised with mounts that genuinely satisfy
    the check. ``persisted`` adds the libvirt state mounts, which is the
    steady state once FB-2's migration has run; pass False to exercise a
    container that predates them.
    """
    import json as _json
    import os as _os

    #: ``compose up`` starts the container, so everything after it reports
    #: running. Without this the post-up wait would spin on the initial
    #: state and time out — which is what the positional lists encoded by
    #: putting a "true" response after the compose call.
    state = {"running": running, "exists": exists}

    def _dispatch(command, *_args, **_kwargs):
        if "compose" in command and " up " in f" {command} ":
            state["running"] = True
            state["exists"] = True
            return MagicMock(ok=True, stdout="")
        if "docker ps -a" in command:
            if not state["exists"]:
                return MagicMock(ok=True, stdout="")
            return MagicMock(
                ok=True,
                stdout="running\n" if state["running"] else "exited\n")
        if runtime._GUEST_PROBE_MARKER in command:
            return MagicMock(
                ok=True,
                stdout=f"{runtime._GUEST_PROBE_MARKER}{guests}\n")
        if "docker inspect" in command and ".Mounts" in command:
            if not state["exists"]:
                return MagicMock(ok=False, stdout="")
            bind_dirs = runtime._collect_bind_mount_dirs(
                _os.path.abspath(runtime.project_dir or _os.getcwd()))
            mounts = [{"Source": d, "Destination": d, "RW": True}
                      for d in bind_dirs]
            if persisted:
                mounts += [
                    {"Source": runtime._state_host_dir(subdir),
                     "Destination": container_path, "RW": True}
                    for subdir, container_path in runtime._PERSISTED_STATE
                ]
            return MagicMock(ok=True, stdout=_json.dumps(mounts))
        if "docker inspect" in command:
            return MagicMock(
                ok=True, stdout="true\n" if state["running"] else "false\n")
        return MagicMock(ok=True, stdout="")

    return _dispatch


def _compose_up_call(mock_run):
    """The ``docker compose ... up`` call recorded by *mock_run*."""
    for call in mock_run.call_args_list:
        cmd = call.args[0]
        if "compose" in cmd and " up " in f" {cmd} ":
            return call
    raise AssertionError(
        f"no compose-up call in "
        f"{[c.args[0] for c in mock_run.call_args_list]}")


class TestDockerComposeRuntime:

    @pytest.fixture(autouse=True)
    def _in_a_directory_of_its_own(self, tmp_path, monkeypatch):
        """A runtime that is given no project directory takes the current
        one, and keeps libvirt's state under ``.boxman/`` there: it must
        not be the directory pytest was started from."""
        monkeypatch.chdir(tmp_path)

    def test_default_container_name(self):
        rt = DockerComposeRuntime()
        assert rt.container_name == "boxman-libvirt-default"

    def test_custom_container_name(self):
        rt = DockerComposeRuntime(config={"runtime_container": "my-ctr"})
        assert rt.container_name == "my-ctr"

    def test_wrap_command(self):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        wrapped = rt.wrap_command("virsh list --all")
        assert wrapped == "docker exec --user root ctr1 bash -c 'virsh list --all'"

    def test_wrap_command_escapes_single_quotes(self):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        wrapped = rt.wrap_command("echo 'hello world'")
        assert "'\\''" in wrapped  # single quotes are escaped
        assert "--user root" in wrapped

    def test_inject_sets_runtime_and_container(self):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        cfg = rt.inject_into_provider_config({"uri": "qemu:///system"})
        assert cfg["runtime"] == "docker-compose"
        assert cfg["runtime_container"] == "ctr1"
        assert cfg["uri"] == "qemu:///system"

    def test_inject_does_not_mutate_original(self):
        """inject_into_provider_config must return a copy, not modify the input."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        original = {"uri": "qemu:///system"}
        enriched = rt.inject_into_provider_config(original)
        assert "runtime" not in original
        assert enriched is not original

    def test_collect_bind_mount_dirs(self):
        rt = DockerComposeRuntime()
        rt.workdirs = ["/home/user/libvirt-tiny", "/home/user/other-workdir"]
        dirs = rt._collect_bind_mount_dirs("/home/user/my-project")
        assert "/home/user/my-project" in dirs
        assert "/home/user/libvirt-tiny" in dirs
        assert "/home/user/other-workdir" in dirs

    def test_collect_bind_mount_dirs_deduplicates(self):
        rt = DockerComposeRuntime()
        rt.workdirs = ["/home/user/my-project"]
        dirs = rt._collect_bind_mount_dirs("/home/user/my-project")
        # /tmp is always added, so expect 2: the project dir + /tmp
        assert len(dirs) == 2

    def test_inject_bind_mounts_into_compose(self, tmp_path):
        """Bind-mount dirs are added as volume entries in docker-compose.yml."""
        import yaml
        compose_path = tmp_path / "docker-compose.yml"
        compose_data = {
            "services": {
                "boxman-libvirt": {
                    "image": "test",
                    "volumes": ["/sys/fs/cgroup:/sys/fs/cgroup:rw"],
                }
            }
        }
        with open(compose_path, "w") as f:
            yaml.dump(compose_data, f)

        rt = DockerComposeRuntime()
        rt._inject_bind_mounts_into_compose(
            str(compose_path),
            ["/home/user/project", "/home/user/workdir"]
        )

        with open(compose_path) as f:
            result = yaml.safe_load(f)

        vols = result["services"]["boxman-libvirt"]["volumes"]
        assert "/home/user/project:/home/user/project" in vols
        assert "/home/user/workdir:/home/user/workdir" in vols
        # original volume still present
        assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in vols

    def test_inject_bind_mounts_no_duplicates(self, tmp_path):
        """Already-present bind paths are not added again."""
        import yaml
        compose_path = tmp_path / "docker-compose.yml"
        compose_data = {
            "services": {
                "svc": {
                    "image": "test",
                    "volumes": ["/home/user/project:/home/user/project"],
                }
            }
        }
        with open(compose_path, "w") as f:
            yaml.dump(compose_data, f)

        rt = DockerComposeRuntime()
        rt._inject_bind_mounts_into_compose(
            str(compose_path), ["/home/user/project"]
        )

        with open(compose_path) as f:
            result = yaml.safe_load(f)

        vols = result["services"]["svc"]["volumes"]
        # should still be only 1 entry
        assert vols.count("/home/user/project:/home/user/project") == 1

    # ------------------------------------------------------------------
    # #85 item 21 — a user-supplied compose file must never be rewritten
    # in place; bind mounts go into an override file under .boxman
    # ------------------------------------------------------------------
    USER_COMPOSE = (
        "# my own runtime — do not touch\n"
        "services:\n"
        "  libvirt:   # the one and only service\n"
        "    image: qemu-libvirt:local\n"
        "    volumes:\n"
        "      - /sys/fs/cgroup:/sys/fs/cgroup:rw\n"
    )

    def _user_compose_setup(self, tmp_path):
        """A runtime configured with a user-owned compose file."""
        user_dir = tmp_path / "userstuff"
        user_dir.mkdir()
        compose_path = user_dir / "docker-compose.yml"
        compose_path.write_text(self.USER_COMPOSE)
        rt = DockerComposeRuntime(config={
            "compose_file": str(compose_path),
            "project_dir": str(tmp_path / "proj"),
        })
        return rt, compose_path

    @staticmethod
    def _ensure_ready_while_running(rt):
        """ensure_ready against a running container that already has every
        mount. docker is stood in for: these tests used to query the
        machine's own, and could stop and copy out of a real
        boxman-libvirt-default (#214)."""
        with patch("invoke.run", side_effect=_docker_cmd_dispatch(rt)), \
             patch.object(rt, "_wait_for_libvirtd"), \
             patch.object(rt, "_log_compose_file"):
            rt.ensure_ready()

    def test_user_compose_file_is_never_rewritten(self, tmp_path):
        """ensure_ready leaves a user-supplied compose file byte-identical
        and drops no .env next to it."""
        rt, compose_path = self._user_compose_setup(tmp_path)

        self._ensure_ready_while_running(rt)

        assert compose_path.read_text() == self.USER_COMPOSE
        assert not (compose_path.parent / ".env").exists()

    def test_user_compose_gets_override_file_in_boxman_dir(self, tmp_path):
        """The bind mounts land in an override file under
        .boxman/runtime/docker, named for compose override merging."""
        rt, compose_path = self._user_compose_setup(tmp_path)

        self._ensure_ready_while_running(rt)

        import yaml
        override = tmp_path / "proj" / ".boxman" / "runtime" / "docker" / \
            "docker-compose.boxman.override.yml"
        assert override.is_file()
        data = yaml.safe_load(override.read_text())
        vols = data["services"]["libvirt"]["volumes"]
        assert f"{tmp_path}/proj:{tmp_path}/proj" in vols
        assert "/tmp:/tmp" in vols
        # .env went into .boxman, not next to the user's file
        assert (override.parent / ".env").is_file()

    def test_override_merged_via_second_f_and_env_file(self, tmp_path):
        """_compose_base_cmd merges the override with a second -f and
        passes the .boxman .env via --env-file for user files."""
        rt, compose_path = self._user_compose_setup(tmp_path)

        self._ensure_ready_while_running(rt)

        cmd = rt._compose_base_cmd(str(compose_path), str(compose_path.parent))
        override = rt._bind_mount_override_path()
        assert f"-f {compose_path}" in cmd
        assert f"-f {override}" in cmd
        assert "--env-file" in cmd
        # user's file is the first -f so its relative paths keep resolving
        # against its own directory
        assert cmd.index(f"-f {compose_path}") < cmd.index(f"-f {override}")

    def test_boxman_owned_compose_still_mutated_in_place(self, tmp_path):
        """The deployed copy under .boxman keeps the old in-place
        injection + neighbouring .env behaviour."""
        runtime_dir = tmp_path / "proj" / ".boxman" / "runtime" / "docker"
        runtime_dir.mkdir(parents=True)
        compose_path = runtime_dir / "docker-compose.yml"
        compose_path.write_text(
            "services:\n  boxman-libvirt:\n    image: test\n")

        rt = DockerComposeRuntime(config={"project_dir": str(tmp_path / "proj")})
        assert rt._is_boxman_owned_compose(str(compose_path))

        with patch.object(rt, "get_compose_file_path",
                          return_value=str(compose_path)), \
             patch.object(rt, "_write_bind_mount_override") as override_mock:
            self._ensure_ready_while_running(rt)

        override_mock.assert_not_called()
        import yaml
        data = yaml.safe_load(compose_path.read_text())
        vols = data["services"]["boxman-libvirt"]["volumes"]
        assert "/tmp:/tmp" in vols
        assert (runtime_dir / ".env").is_file()

    def test_compose_base_cmd_quotes_paths_with_spaces(self, tmp_path):
        rt = DockerComposeRuntime(config={"project_dir": str(tmp_path)})
        compose_dir = tmp_path / "my dir"
        compose_dir.mkdir()
        compose_path = compose_dir / "docker-compose.yml"
        compose_path.write_text("services: {}\n")
        cmd = rt._compose_base_cmd(str(compose_path), str(compose_dir))
        tokens = shlex.split(cmd)
        assert str(compose_path) in tokens
        assert str(compose_dir) in tokens

    def test_override_dedups_volumes_already_in_user_file(self, tmp_path):
        rt, compose_path = self._user_compose_setup(tmp_path)
        override_path = rt._write_bind_mount_override(
            str(compose_path), ["/sys/fs/cgroup", "/data"])
        import yaml
        data = yaml.safe_load(open(override_path))
        vols = data["services"]["libvirt"]["volumes"]
        # /sys/fs/cgroup is already in the user's file; /data is not. The
        # libvirt state mounts come too — they live in the bundled compose
        # file, so without them a user-supplied one never persists state
        # and every run re-migrates (#164 FB-2 review).
        assert "/data:/data" in vols
        assert "/sys/fs/cgroup:/sys/fs/cgroup" not in vols
        assert set(vols) - {"/data:/data"} == {
            f"{src}:{dst}" for src, dst in rt._state_mount_pairs()}
        assert compose_path.read_text() == self.USER_COMPOSE

    def test_write_bind_mount_override_no_services(self, tmp_path):
        compose_path = tmp_path / "docker-compose.yml"
        compose_path.write_text("{}\n")
        rt = DockerComposeRuntime(config={"project_dir": str(tmp_path)})
        assert rt._write_bind_mount_override(str(compose_path), ["/x"]) is None

    @patch("invoke.run")
    def test_ensure_ready_skips_compose_up_when_already_running(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})

        mock_run.side_effect = _docker_cmd_dispatch(rt)

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override"), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"):
            rt.ensure_ready()

        calls = [c.args[0] for c in mock_run.call_args_list]
        assert not any("compose" in c and "up" in c for c in calls)

    @patch("invoke.run")
    def test_ensure_ready_starts_compose_when_not_running(self, mock_run):
        rt = DockerComposeRuntime(config={
            "runtime_container": "ctr1",
            "compose_file": "/dev/null",
            "ready_timeout": 5,
        })

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override"), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"), \
             patch.object(rt, "verify_workdirs_accessible"):
            mock_run.side_effect = _docker_cmd_dispatch(rt, running=False)

            rt.ensure_ready()

            calls = [c.args[0] for c in mock_run.call_args_list]
            assert any("compose" in c and "up" in c for c in calls)

    @patch("invoke.run")
    @patch("boxman.runtime.docker_compose.time.sleep")
    def test_ensure_ready_raises_on_timeout(self, mock_sleep, mock_run):
        rt = DockerComposeRuntime(config={
            "runtime_container": "ctr1",
            "ready_timeout": 0,
        })

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override"), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"):
            mock_run.side_effect = _docker_cmd_dispatch(rt, running=False)

            with pytest.raises(RuntimeError, match="did not start"):
                rt.ensure_ready()

    @patch("invoke.run")
    def test_ensure_ready_checks_libvirtd_after_container_is_running(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})

        mock_run.side_effect = _docker_cmd_dispatch(rt)

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override"), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"):
            rt.ensure_ready()

        calls = [c.args[0] for c in mock_run.call_args_list]
        assert any("virsh version" in c for c in calls)
        # the English locale is set in the container's shell, where virsh is
        assert (f"docker exec --user root ctr1 bash -c '{ENGLISH} virsh "
                f"version'") in calls

    def test_compose_file_from_env_var(self, tmp_path, monkeypatch):
        """BOXMAN_COMPOSE_FILE env var should be used when no explicit
        compose_file is configured."""
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("version: '3'\n")
        monkeypatch.setenv("BOXMAN_COMPOSE_FILE", str(compose))

        rt = DockerComposeRuntime()
        # disable bundled asset lookup so env var is tested in isolation
        with patch.object(rt, "_deploy_bundled_assets", return_value=None):
            assert rt.get_compose_file_path() == str(compose)

    def test_compose_file_explicit_config_takes_precedence(self, tmp_path, monkeypatch):
        """Explicit compose_file in config takes precedence over env var."""
        explicit = tmp_path / "explicit.yml"
        explicit.write_text("version: '3'\n")
        env_file = tmp_path / "env.yml"
        env_file.write_text("version: '3'\n")
        monkeypatch.setenv("BOXMAN_COMPOSE_FILE", str(env_file))

        rt = DockerComposeRuntime(config={"compose_file": str(explicit)})
        assert rt.get_compose_file_path() == str(explicit)

    def test_compose_file_missing_raises(self, monkeypatch):
        """FileNotFoundError when no compose file can be found anywhere."""
        # ensure env var doesn't interfere
        monkeypatch.delenv("BOXMAN_COMPOSE_FILE", raising=False)
        rt = DockerComposeRuntime(config={
            "compose_file": "/nonexistent/path/docker-compose.yml"
        })
        with pytest.raises(FileNotFoundError):
            rt.get_compose_file_path()

    def test_compose_file_from_bundled_assets(self, tmp_path):
        """Bundled assets in boxman/assets/docker/ are used as last resort."""
        # Create a fake asset directory
        asset_dir = tmp_path / "assets" / "docker"
        asset_dir.mkdir(parents=True)
        (asset_dir / "docker-compose.yml").write_text("version: '3'\n")
        (asset_dir / "Dockerfile").write_text("FROM scratch\n")
        (asset_dir / "entrypoint.sh").write_text("#!/bin/bash\n")

        # Use a temp project dir so _deploy_bundled_assets doesn't find
        # existing files from a real .boxman/ directory
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        rt = DockerComposeRuntime()
        rt.project_dir = str(project_dir)
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            result = rt.get_compose_file_path()
            expected = str(project_dir / ".boxman" / "runtime" / "docker" / "docker-compose.yml")
            assert result == expected

    def _make_bundled_project(self, tmp_path):
        """Fake bundled asset source + empty project dir."""
        asset_dir = tmp_path / "assets" / "docker"
        asset_dir.mkdir(parents=True)
        (asset_dir / "docker-compose.yml").write_text("version: '3'\n")
        (asset_dir / "Dockerfile").write_text("FROM scratch\n")
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        rt = DockerComposeRuntime()
        rt.project_dir = str(project_dir)
        return rt, asset_dir, project_dir

    def test_bundled_assets_redeployed_when_source_changes(self, tmp_path):
        """A stale .boxman/runtime/docker copy must be refreshed when the
        package's bundled assets change (issue #81)."""
        rt, asset_dir, project_dir = self._make_bundled_project(tmp_path)
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            rt._deploy_bundled_assets()
            deployed = (
                project_dir / ".boxman" / "runtime" / "docker" / "Dockerfile")
            assert deployed.read_text() == "FROM scratch\n"

            # package ships a fixed Dockerfile
            (asset_dir / "Dockerfile").write_text("FROM ubuntu:24.04\n")
            rt._deploy_bundled_assets()
            assert deployed.read_text() == "FROM ubuntu:24.04\n"

    def test_bundled_assets_reused_when_unchanged(self, tmp_path):
        """When the deployed fingerprint matches the bundled source the
        existing copy is reused as-is (no redeploy)."""
        rt, asset_dir, project_dir = self._make_bundled_project(tmp_path)
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            rt._deploy_bundled_assets()
            marker = (
                project_dir / ".boxman" / "runtime" / "docker"
                / ".assets-fingerprint")
            assert marker.is_file()

            # a local tweak with a still-valid fingerprint is left alone
            deployed = (
                project_dir / ".boxman" / "runtime" / "docker" / "Dockerfile")
            deployed.write_text("FROM local-tweak\n")
            rt._deploy_bundled_assets()
            assert deployed.read_text() == "FROM local-tweak\n"

    def test_bundled_assets_legacy_deploy_without_fingerprint(self, tmp_path):
        """Assets deployed before fingerprinting existed (no marker file)
        are redeployed once so staleness can be tracked going forward."""
        rt, asset_dir, project_dir = self._make_bundled_project(tmp_path)
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            rt._deploy_bundled_assets()
            local_dir = project_dir / ".boxman" / "runtime" / "docker"
            marker = local_dir / ".assets-fingerprint"
            marker.unlink()
            (local_dir / "Dockerfile").write_text("FROM ancient\n")

            rt._deploy_bundled_assets()
            assert (local_dir / "Dockerfile").read_text() == "FROM scratch\n"
            assert marker.is_file()

    def test_redeploy_removes_files_dropped_from_source(self, tmp_path):
        """A file removed from the package's bundled assets must not
        linger in the deployed copy after a redeploy."""
        rt, asset_dir, project_dir = self._make_bundled_project(tmp_path)
        (asset_dir / "entrypoint.sh").write_text("#!/bin/bash\n")
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            rt._deploy_bundled_assets()
            local_dir = project_dir / ".boxman" / "runtime" / "docker"
            assert (local_dir / "entrypoint.sh").is_file()

            # package drops entrypoint.sh and changes the Dockerfile
            (asset_dir / "entrypoint.sh").unlink()
            (asset_dir / "Dockerfile").write_text("FROM ubuntu:24.04\n")
            rt._deploy_bundled_assets()

            assert not (local_dir / "entrypoint.sh").exists()
            assert (local_dir / "Dockerfile").read_text() == "FROM ubuntu:24.04\n"

    def test_redeploy_preserves_runtime_state(self, tmp_path):
        """data/ and .env in the deployed dir are runtime state and must
        survive a redeploy."""
        rt, asset_dir, project_dir = self._make_bundled_project(tmp_path)
        with patch.object(
            rt, "_find_asset_source_dir", return_value=str(asset_dir)
        ):
            rt._deploy_bundled_assets()
            local_dir = project_dir / ".boxman" / "runtime" / "docker"
            (local_dir / "data").mkdir()
            (local_dir / "data" / "state.txt").write_text("keep me\n")
            (local_dir / ".env").write_text("BOXMAN_FOO=bar\n")

            (asset_dir / "Dockerfile").write_text("FROM ubuntu:24.04\n")
            rt._deploy_bundled_assets()

            assert (local_dir / "data" / "state.txt").read_text() == "keep me\n"
            assert (local_dir / ".env").read_text() == "BOXMAN_FOO=bar\n"

    def test_fingerprint_ignores_excludes_at_any_depth(self, tmp_path):
        """data/ and .env are excluded from the fingerprint everywhere,
        matching the copytree ignore semantics."""
        rt, asset_dir, _ = self._make_bundled_project(tmp_path)
        nested = asset_dir / "conf"
        nested.mkdir()
        (nested / "settings.yml").write_text("a: 1\n")

        before = rt._assets_fingerprint(str(asset_dir))
        (nested / ".env").write_text("SECRET=1\n")
        (nested / "data").mkdir()
        (nested / "data" / "state.bin").write_text("x\n")
        after = rt._assets_fingerprint(str(asset_dir))

        assert before == after

    def test_bundled_assets_not_found_falls_through(self, tmp_path, monkeypatch):
        """When bundled assets don't exist and no other source is configured,
        FileNotFoundError is raised."""
        monkeypatch.delenv("BOXMAN_COMPOSE_FILE", raising=False)

        # Use a temp project dir so no existing .boxman/ is found
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        rt = DockerComposeRuntime()
        rt.project_dir = str(project_dir)
        with patch.object(rt, "_find_asset_source_dir", return_value=None):
            with pytest.raises(FileNotFoundError, match="cannot locate"):
                rt.get_compose_file_path()

    @patch("invoke.run")
    def test_ensure_ready_passes_project_dir_to_compose(self, mock_run,
                                                        tmp_path):
        """ensure_ready must pass BOXMAN_PROJECT_DIR so the container
        bind-mounts the project directory."""
        rt = DockerComposeRuntime(config={
            "runtime_container": "ctr1",
            "compose_file": "/dev/null",
            "ready_timeout": 5,
        })
        # a real directory: ensure_ready now creates the data dir itself,
        # so that docker does not create it as root (#164 FB-2 review)
        rt.project_dir = str(tmp_path / "my-project")

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override"), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"), \
             patch.object(rt, "verify_workdirs_accessible"):
            mock_run.side_effect = _docker_cmd_dispatch(rt, running=False)

            rt.ensure_ready()

            env_kwarg = _compose_up_call(mock_run).kwargs.get("env", {})
            assert env_kwarg.get("BOXMAN_PROJECT_DIR") == rt.project_dir
            assert "BOXMAN_DATA_DIR" in env_kwarg
            assert "HOST_UID" in env_kwarg
            assert "HOST_GID" in env_kwarg

    @patch("invoke.run")
    def test_ensure_ready_injects_workdirs_into_compose(self, mock_run,
                                                       tmp_path):
        """ensure_ready must pass workdirs as bind-mount volumes (to the
        override file for a user-supplied compose file)."""
        rt = DockerComposeRuntime(config={
            "runtime_container": "ctr1",
            "compose_file": "/dev/null",
            "ready_timeout": 5,
        })
        rt.project_dir = str(tmp_path / "my-project")
        rt.workdirs = [str(tmp_path / "libvirt-tiny")]

        inject_calls = []

        def mock_inject(compose_path, bind_dirs):
            inject_calls.append(bind_dirs)

        with patch.object(rt, "get_compose_file_path", return_value="/tmp/docker-compose.yml"), \
             patch.object(rt, "_write_bind_mount_override", side_effect=mock_inject), \
             patch.object(rt, "_write_env_file"), \
             patch.object(rt, "_log_compose_file"), \
             patch.object(rt, "verify_workdirs_accessible"):
            mock_run.side_effect = _docker_cmd_dispatch(rt, running=False)

            rt.ensure_ready()

            assert len(inject_calls) == 1
            assert rt.project_dir in inject_calls[0]
            assert str(tmp_path / "libvirt-tiny") in inject_calls[0]


class TestVerifyWorkdirsAccessible:

    @patch("invoke.run")
    def test_passes_when_all_dirs_accessible(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        mock_run.return_value = MagicMock(ok=True)

        rt.verify_workdirs_accessible([
            "/home/user/project", "/home/user/templates"
        ])

        calls = [c.args[0] for c in mock_run.call_args_list]
        assert len(calls) == 2
        assert all("docker exec --user root ctr1" in c for c in calls)
        assert all("test -d" in c and "-w" in c for c in calls)

    @patch("invoke.run")
    def test_raises_listing_missing_dirs(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        mock_run.side_effect = [
            MagicMock(ok=True),
            MagicMock(ok=False),
            MagicMock(ok=False),
        ]

        with patch.object(rt, "get_compose_file_path",
                          return_value="/tmp/docker-compose.yml"):
            with pytest.raises(RuntimeError) as exc_info:
                rt.verify_workdirs_accessible([
                    "/home/user/ok",
                    "/home/user/missing1",
                    "/home/user/missing2",
                ])

        msg = str(exc_info.value)
        assert "/home/user/missing1" in msg
        assert "/home/user/missing2" in msg
        assert "/home/user/ok" not in msg
        assert "ctr1" in msg

    @patch("invoke.run")
    def test_defaults_to_collected_bind_mount_dirs(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/home/user/my-project"
        rt.workdirs = ["/home/user/libvirt-tiny"]
        mock_run.return_value = MagicMock(ok=True)

        rt.verify_workdirs_accessible()

        calls = [c.args[0] for c in mock_run.call_args_list]
        joined = "\n".join(calls)
        assert "/home/user/my-project" in joined
        assert "/home/user/libvirt-tiny" in joined
        assert "/tmp" in joined


class TestDockerComposeDestroyRuntime:

    @patch("invoke.run")
    def test_destroy_runtime_cleans_data_dirs_inside_container(self, mock_run):
        """When the container is running, destroy_runtime should exec rm -rf
        inside it before running docker compose down."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/tmp/test-project"

        mock_inspect_running = MagicMock(ok=True, stdout="true\n")
        mock_rm = MagicMock(ok=True)
        mock_down = MagicMock(ok=True)
        mock_run.side_effect = [mock_inspect_running, mock_rm, mock_down]

        with patch.object(rt, "get_compose_file_path",
                          return_value="/tmp/test-project/.boxman/runtime/docker/docker-compose.yml"):
            result = rt.destroy_runtime()

        calls = [c.args[0] for c in mock_run.call_args_list]
        # Second call should be the in-container cleanup
        assert "docker exec --user root" in calls[1]
        assert "rm -rf" in calls[1]
        assert "/var/run/libvirt/*" in calls[1]
        assert "/var/lib/libvirt/images/*" in calls[1]
        assert "/etc/boxman/ssh/*" in calls[1]
        # Third call should be docker compose down
        assert "down --volumes --remove-orphans" in calls[2]
        assert result == "/tmp/test-project/.boxman"

    @patch("invoke.run")
    def test_destroy_runtime_skips_cleanup_when_container_not_running(self, mock_run):
        """When the container is not running, destroy_runtime should skip
        the in-container cleanup and go straight to docker compose down."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/tmp/test-project"

        mock_inspect_not_running = MagicMock(ok=True, stdout="false\n")
        mock_down = MagicMock(ok=True)
        mock_run.side_effect = [mock_inspect_not_running, mock_down]

        with patch.object(rt, "get_compose_file_path",
                          return_value="/tmp/test-project/.boxman/runtime/docker/docker-compose.yml"):
            result = rt.destroy_runtime()

        calls = [c.args[0] for c in mock_run.call_args_list]
        assert len(calls) == 2
        # First call is the inspect, second is compose down
        assert "docker inspect" in calls[0]
        assert "down --volumes --remove-orphans" in calls[1]
        assert result == "/tmp/test-project/.boxman"

    @patch("invoke.run")
    def test_destroy_runtime_continues_if_cleanup_fails(self, mock_run):
        """If the in-container cleanup fails, destroy_runtime should still
        proceed with docker compose down."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/tmp/test-project"

        mock_inspect_running = MagicMock(ok=True, stdout="true\n")
        mock_run.side_effect = [
            mock_inspect_running,
            Exception("container exec failed"),
            MagicMock(ok=True),  # compose down
        ]

        with patch.object(rt, "get_compose_file_path",
                          return_value="/tmp/test-project/.boxman/runtime/docker/docker-compose.yml"):
            result = rt.destroy_runtime()

        # Should still return the .boxman path despite cleanup failure
        assert result == "/tmp/test-project/.boxman"

    @patch("invoke.run")
    def test_destroy_runtime_raises_when_compose_down_reports_failure(
            self, mock_run):
        """A failed ``docker compose down`` used to be a warning, and the
        .boxman path came back as if the runtime were gone — so the caller
        went on to delete the workspace, the generated files and the cache
        entry over a container that is still up."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/tmp/test-project"

        mock_run.side_effect = [
            MagicMock(ok=True, stdout="false\n"),               # inspect
            MagicMock(ok=False, stderr="network ctr1_default in use\n"),
        ]

        with patch.object(
                rt, "get_compose_file_path",
                return_value="/tmp/test-project/.boxman/runtime/docker/"
                             "docker-compose.yml"):
            with pytest.raises(ProvisionError, match="down --volumes"):
                rt.destroy_runtime()

    @patch("invoke.run")
    def test_destroy_runtime_raises_when_compose_down_errors(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = "/tmp/test-project"

        mock_run.side_effect = [
            MagicMock(ok=True, stdout="false\n"),               # inspect
            Exception("docker daemon gone"),
        ]

        with patch.object(
                rt, "get_compose_file_path",
                return_value="/tmp/test-project/.boxman/runtime/docker/"
                             "docker-compose.yml"):
            with pytest.raises(ProvisionError,
                               match="docker compose down failed"):
                rt.destroy_runtime()

    def test_destroy_runtime_returns_none_when_no_compose_file(self, monkeypatch):
        """When no compose file exists, destroy_runtime returns None."""
        monkeypatch.delenv("BOXMAN_COMPOSE_FILE", raising=False)
        rt = DockerComposeRuntime(config={
            "compose_file": "/nonexistent/docker-compose.yml"
        })
        result = rt.destroy_runtime()
        assert result is None

    @patch("invoke.run")
    def test_plan_destroy_runtime_with_running_container(self, mock_run, tmp_path):
        """plan_destroy_runtime should list cleanup, compose down, and dir removal."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = str(tmp_path)

        # Create the .boxman dir so the plan detects it
        boxman_dir = tmp_path / ".boxman"
        boxman_dir.mkdir()

        # _container_is_running returns True
        mock_run.return_value = MagicMock(ok=True, stdout="true\n")

        with patch.object(rt, "get_compose_file_path",
                          return_value=str(tmp_path / ".boxman/runtime/docker/docker-compose.yml")):
            plan = rt.plan_destroy_runtime()

        assert len(plan["actions"]) == 3
        assert "clean up" in plan["actions"][0]
        assert "tear down" in plan["actions"][1]
        assert "remove directory" in plan["actions"][2]
        assert len(plan["commands"]) == 2
        assert "docker exec" in plan["commands"][0]
        assert "down --volumes" in plan["commands"][1]
        assert str(boxman_dir) in plan["paths_to_delete"]
        assert plan["container_running"] is True

    @patch("invoke.run")
    def test_plan_destroy_runtime_container_not_running(self, mock_run, tmp_path):
        """When container is not running, plan should omit the exec cleanup."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        rt.project_dir = str(tmp_path)

        boxman_dir = tmp_path / ".boxman"
        boxman_dir.mkdir()

        mock_run.return_value = MagicMock(ok=True, stdout="false\n")

        with patch.object(rt, "get_compose_file_path",
                          return_value=str(tmp_path / ".boxman/runtime/docker/docker-compose.yml")):
            plan = rt.plan_destroy_runtime()

        assert len(plan["actions"]) == 2
        assert "tear down" in plan["actions"][0]
        assert "remove directory" in plan["actions"][1]
        assert len(plan["commands"]) == 1
        assert "down --volumes" in plan["commands"][0]
        assert plan["container_running"] is False

    def test_plan_destroy_runtime_no_compose_file(self, monkeypatch):
        """When no compose file exists, plan should indicate nothing to do."""
        monkeypatch.delenv("BOXMAN_COMPOSE_FILE", raising=False)
        rt = DockerComposeRuntime(config={
            "compose_file": "/nonexistent/docker-compose.yml"
        })
        plan = rt.plan_destroy_runtime()
        assert "nothing to tear down" in plan["actions"][0]
        assert plan["commands"] == []
        assert plan["paths_to_delete"] == []


#: what an lstat of a directory answers, for the scripted lookups below
_A_DIRECTORY = os.stat_result((stat.S_IFDIR | 0o755,) + (0,) * 9)


class TestManagerDestroyRuntimeCleanup:
    """Tests for the manager-level docker fallback when shutil.rmtree fails
    on root-owned leftover directories."""

    @staticmethod
    def _make_cli_args(auto_accept=True):
        args = MagicMock()
        args.auto_accept = auto_accept
        return args

    # the path is made up: whether it is there is scripted as the one strict
    # lookup that answers every gate (#221 review R4, R4a)
    @patch("boxman.manager_parts.flows.shutil.rmtree")
    @patch("boxman.manager_parts.flows.FlowsMixin._lookup")
    def test_docker_fallback_when_boxman_dir_survives_rmtree(
        self, mock_lookup, mock_rmtree, fake_shell
    ):
        """When shutil.rmtree leaves root-owned dirs behind, the manager
        should use a throwaway docker container to clean them up."""
        from boxman.manager import BoxmanManager

        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"

        mock_runtime = MagicMock(spec=DockerComposeRuntime)
        mock_runtime.name = "docker-compose"
        mock_runtime.destroy_runtime.return_value = "/tmp/proj/.boxman"
        mock_runtime.plan_destroy_runtime.return_value = {
            "actions": ["tear down docker-compose environment"],
            "commands": ["docker compose down --volumes"],
            "paths_to_delete": ["/tmp/proj/.boxman"],
        }
        mgr._runtime_instance = mock_runtime

        # lookups:
        # 1. destroy_runtime: "is boxman_dir present?" → a directory
        # 2. _force_rmtree enter guard → a directory
        # 3. _force_rmtree post-shutil.rmtree check → still there
        # 4. _force_rmtree final check → gone (docker cleaned it)
        mock_lookup.side_effect = [_A_DIRECTORY] * 3 + [None]
        fake_shell.on("docker", "run")

        mgr.destroy_runtime(self._make_cli_args())

        # shutil.rmtree called twice: initial attempt + after docker cleanup
        assert mock_rmtree.call_count == 2
        # docker run called with alpine rm -rf: the whole command, since
        # each word of it decides what is removed, and from where. The line
        # for sh takes the hidden entries too, and never fails the cleanup.
        assert fake_shell.ran("docker", "run").argv == [
            "docker", "run", "--rm",
            "-v", f"{os.path.realpath('/tmp/proj/.boxman')}:/cleanup",
            "alpine", "sh", "-c", "rm -rf /cleanup/* /cleanup/.[!.]* || true"]

    @patch("boxman.manager_parts.flows.shutil.rmtree")
    @patch("boxman.manager_parts.flows.FlowsMixin._lookup")
    def test_no_docker_fallback_when_rmtree_succeeds(
        self, mock_lookup, mock_rmtree, fake_shell
    ):
        """When shutil.rmtree fully removes .boxman, no docker fallback."""
        from boxman.manager import BoxmanManager

        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"

        mock_runtime = MagicMock(spec=DockerComposeRuntime)
        mock_runtime.name = "docker-compose"
        mock_runtime.destroy_runtime.return_value = "/tmp/proj/.boxman"
        mock_runtime.plan_destroy_runtime.return_value = {
            "actions": ["tear down docker-compose environment"],
            "commands": ["docker compose down --volumes"],
            "paths_to_delete": ["/tmp/proj/.boxman"],
        }
        mgr._runtime_instance = mock_runtime

        # lookups:
        # 1. destroy_runtime: "is boxman_dir present?" → a directory
        # 2. _force_rmtree enter guard → a directory
        # 3. _force_rmtree post-shutil.rmtree check → gone (rmtree worked)
        mock_lookup.side_effect = [_A_DIRECTORY] * 2 + [None]

        mgr.destroy_runtime(self._make_cli_args())

        assert mock_rmtree.call_count == 1
        assert fake_shell.calls == []

    @patch("builtins.input", return_value="n")
    def test_prompt_aborts_on_no(self, mock_input):
        """When the user answers 'n', destroy_runtime should abort."""
        from boxman.manager import BoxmanManager

        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"

        mock_runtime = MagicMock(spec=DockerComposeRuntime)
        mock_runtime.name = "docker-compose"
        mock_runtime.plan_destroy_runtime.return_value = {
            "actions": ["tear down docker-compose environment"],
            "commands": ["docker compose down --volumes"],
            "paths_to_delete": ["/tmp/proj/.boxman"],
        }
        mgr._runtime_instance = mock_runtime

        mgr.destroy_runtime(self._make_cli_args(auto_accept=False))

        mock_input.assert_called_once()
        mock_runtime.destroy_runtime.assert_not_called()

    @patch("boxman.manager_parts.flows.shutil.rmtree")
    @patch("boxman.manager_parts.flows.os.path.isdir", return_value=False)
    @patch("builtins.input", return_value="y")
    def test_prompt_proceeds_on_yes(self, mock_input, mock_isdir, mock_rmtree):
        """When the user answers 'y', destroy_runtime should proceed."""
        from boxman.manager import BoxmanManager

        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"

        mock_runtime = MagicMock(spec=DockerComposeRuntime)
        mock_runtime.name = "docker-compose"
        mock_runtime.destroy_runtime.return_value = "/tmp/proj/.boxman"
        mock_runtime.plan_destroy_runtime.return_value = {
            "actions": ["tear down docker-compose environment"],
            "commands": ["docker compose down --volumes"],
            "paths_to_delete": ["/tmp/proj/.boxman"],
        }
        mgr._runtime_instance = mock_runtime

        mgr.destroy_runtime(self._make_cli_args(auto_accept=False))

        mock_input.assert_called_once()
        mock_runtime.destroy_runtime.assert_called_once()

    @patch("boxman.manager_parts.flows.shutil.rmtree")
    @patch("boxman.manager_parts.flows.os.path.isdir", return_value=False)
    def test_auto_accept_skips_prompt(self, mock_isdir, mock_rmtree):
        """With --auto-accept, no input prompt should be shown."""
        from boxman.manager import BoxmanManager

        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"

        mock_runtime = MagicMock(spec=DockerComposeRuntime)
        mock_runtime.name = "docker-compose"
        mock_runtime.destroy_runtime.return_value = "/tmp/proj/.boxman"
        mock_runtime.plan_destroy_runtime.return_value = {
            "actions": ["tear down docker-compose environment"],
            "commands": ["docker compose down --volumes"],
            "paths_to_delete": ["/tmp/proj/.boxman"],
        }
        mgr._runtime_instance = mock_runtime

        with patch("builtins.input") as mock_input:
            mgr.destroy_runtime(self._make_cli_args(auto_accept=True))
            mock_input.assert_not_called()

        mock_runtime.destroy_runtime.assert_called_once()


class TestBoxmanManagerRuntimeIntegration:

    def test_manager_default_runtime_is_local(self):
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        assert mgr.runtime == "local"

    def test_manager_runtime_setter(self):
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"
        assert mgr.runtime == "docker-compose"
        assert mgr.runtime_instance.name == "docker-compose"

    def test_manager_runtime_resets_on_change(self):
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"
        inst1 = mgr.runtime_instance
        mgr.runtime = "local"
        inst2 = mgr.runtime_instance
        assert inst1 is not inst2
        assert inst2.name == "local"

    def test_get_provider_config_with_runtime(self):
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        mgr.runtime = "docker-compose"
        enriched = mgr.get_provider_config_with_runtime({"uri": "qemu:///system"})
        assert enriched["runtime"] == "docker-compose"
        assert enriched["runtime_container"] == "boxman-libvirt-default"
        assert enriched["uri"] == "qemu:///system"

    def test_get_provider_config_local_runtime(self):
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        mgr.runtime = "local"
        enriched = mgr.get_provider_config_with_runtime({"uri": "qemu:///system"})
        assert enriched["runtime"] == "local"
        assert "runtime_container" not in enriched

    def test_ensure_ready_called_on_local_is_noop(self):
        """Local runtime ensure_ready should be a safe no-op."""
        from boxman.manager import BoxmanManager
        mgr = BoxmanManager()
        mgr.runtime = "local"
        mgr.runtime_instance.ensure_ready()  # must not raise


class TestMayHoldVms:
    """What a runtime can tell of the project's VMs before it is started,
    running nothing: ``up`` makes provision's checks of the config then,
    when there can be none."""

    @pytest.fixture(autouse=True)
    def nothing_runs(self, tmp_path, monkeypatch, fake_shell):
        """No command is answered, so one that runs fails the test."""
        monkeypatch.delenv("BOXMAN_COMPOSE_FILE", raising=False)
        monkeypatch.chdir(tmp_path)

    @staticmethod
    def _of(project, **config):
        runtime = DockerComposeRuntime(config=config)
        project.mkdir(exist_ok=True)
        runtime.bind_project(str(project / "conf.yml"), {"project": "p"})
        return runtime

    def test_the_local_runtime_cannot_tell(self):
        assert LocalRuntime().may_hold_vms()

    def test_one_never_started_holds_none(self, tmp_path):
        assert not self._of(tmp_path / "prj").may_hold_vms()

    def test_assets_put_there_are_no_start(self, tmp_path):
        """destroy's plan deploys them, whatever is answered to it."""
        runtime = self._of(tmp_path / "prj")
        assert runtime.get_compose_file_path()

        assert (tmp_path / "prj" / ".boxman" / "runtime" / "docker").is_dir()
        assert not runtime.may_hold_vms()

    def test_one_whose_start_made_its_data_directory_may(self, tmp_path):
        runtime = self._of(tmp_path / "prj")
        runtime._prepare_data_dir()

        assert runtime.may_hold_vms()

    @pytest.mark.parametrize("by", ["config", "environment"])
    def test_data_kept_beside_the_users_compose_file_counts(
            self, tmp_path, monkeypatch, by):
        """Where an older boxman kept it: the start says to move it."""
        mine = tmp_path / "mine" / "docker-compose.yml"
        (mine.parent / "data").mkdir(parents=True)
        if by == "environment":
            monkeypatch.setenv("BOXMAN_COMPOSE_FILE", str(mine))
        runtime = self._of(tmp_path / "prj", **(
            {"compose_file": str(mine)} if by == "config" else {}))

        assert runtime.may_hold_vms()
        (mine.parent / "data").rmdir()
        assert not runtime.may_hold_vms()

    def test_one_that_cannot_be_looked_up_counts(self, tmp_path, monkeypatch):
        def refused(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", path)

        runtime = self._of(tmp_path / "prj")
        monkeypatch.setattr("boxman.runtime.docker_compose.os.lstat", refused)

        assert runtime.may_hold_vms()


class TestDockerComposeRuntimeBridgeConflict:
    """Tests documenting the bridge name conflict when runtime=docker-compose.

    The fix uses ``virsh net-list`` + ``virsh net-dumpxml`` to discover bridges
    managed by libvirt in the **current runtime**, and filters the boxman cache
    by runtime scope. Host bridges visible via ``brctl show`` are no longer
    used for bridge allocation.
    """

    @patch("invoke.run")
    def test_brctl_show_sees_host_bridges_inside_container(self, mock_run):
        """Demonstrates that brctl show inside the container returns host bridges,
        which is why virsh net-list is used instead."""
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})

        # Simulate brctl show output that includes host bridges
        host_brctl_output = (
            "bridge name\tbridge id\t\tSTP enabled\tinterfaces\n"
            "virbr0\t\t8000.525400d2b101\tyes\n"
            "virbr1\t\t8000.525400001185\tyes\n"  # surfvpn on host
            "virbr2\t\t8000.525400001185\tyes\n"  # ubuntu desktop on host
            "docker0\t\t8000.7e6cfa9db8e5\tno\n"
        )
        mock_result = MagicMock(ok=True, stdout=host_brctl_output)
        mock_run.return_value = mock_result

        wrapped_cmd = rt.wrap_command("brctl show")
        result = mock_run(wrapped_cmd, hide=True, warn=True)

        # The output contains host bridges that don't belong to this runtime
        assert "virbr1" in result.stdout
        assert "virbr2" in result.stdout

    def test_cache_filtering_by_runtime(self):
        """Projects registered under a different runtime should be ignored
        during conflict checks."""
        from unittest.mock import MagicMock, patch

        from boxman.manager import BoxmanManager
        from boxman.providers.libvirt.net import Network

        mgr = BoxmanManager()
        mgr._runtime_name = 'docker-compose'
        mgr.config = {'project': 'test_project'}

        # Simulate cache with a host-runtime project using virbr1
        mgr.cache = MagicMock()
        mgr.cache.projects = {
            'surfvpn': {
                'conf': '/some/path',
                'runtime': 'local',
                'networks': {
                    'surfvpn_nat': {
                        'ip_address': '192.168.12.1',
                        'bridge_name': 'virbr1',
                    }
                }
            }
        }

        info = {'mode': 'nat', 'ip': {'address': '192.168.123.1', 'netmask': '255.255.255.0'}}
        with patch.object(Network, 'find_available_bridge_name', return_value='virbr1'):
            network = Network(
                name='test_net',
                info=info,
                provider_config={},
                project_context=mgr.project_context(),
            )
            network.bridge_name = 'virbr1'

            # Should NOT raise because surfvpn is in 'local' runtime
            # and we are in 'docker-compose' runtime
            network.check_network_exists()  # must not raise

    def test_cache_conflict_same_runtime(self):
        """Projects in the same runtime SHOULD trigger conflicts."""
        from unittest.mock import MagicMock, patch

        from boxman.manager import BoxmanManager
        from boxman.providers.libvirt.net import Network

        mgr = BoxmanManager()
        mgr._runtime_name = 'docker-compose'
        mgr.config = {'project': 'test_project'}

        mgr.cache = MagicMock()
        mgr.cache.projects = {
            'other_project': {
                'conf': '/some/path',
                'runtime': 'docker-compose',
                'networks': {
                    'other_nat': {
                        'ip_address': '192.168.123.1',
                        'bridge_name': 'virbr1',
                    }
                }
            }
        }

        info = {'mode': 'nat', 'ip': {'address': '192.168.123.1', 'netmask': '255.255.255.0'}}
        with patch.object(Network, 'find_available_bridge_name', return_value='virbr1'):
            network = Network(
                name='test_net',
                info=info,
                provider_config={},
                project_context=mgr.project_context(),
            )
            network.bridge_name = 'virbr1'

            # SHOULD raise because other_project is in same runtime — and
            # because its network really is defined there. A cached entry
            # whose network no longer exists is ignored instead (see
            # test_net_reconcile.py::TestCacheSelfConflict).
            import pytest
            with patch.object(Network, '_listed_networks',
                              return_value=['other_nat']):
                with pytest.raises(RuntimeError, match="conflicts"):
                    network.check_network_exists()

    def test_virsh_net_list_should_be_used_for_bridge_discovery(self):
        """Document that virsh net-list is the correct way to discover
        bridges in the current runtime scope.

        Inside a fresh docker-compose container, ``virsh net-list --all``
        returns only the ``default`` network (virbr0). The host bridges
        (virbr1, virbr2, etc.) are NOT libvirt networks in this runtime
        and should be ignored by the bridge allocator.
        """
        # Expected virsh net-list output inside a fresh container:
        expected_virsh_output = (
            " Name      State    Autostart   Persistent\n"
            "----------------------------------------------\n"
            " default   active   yes         yes\n"
        )
        # Only virbr0 should be considered "taken" — virbr1 should be
        # available for the new project's network.
        assert "default" in expected_virsh_output


class TestMountMapping:
    """#164 FBN-17 — the bind-dir check has to validate the *mapping*.

    `test -d /var/tmp` passes inside a container that has its own
    /var/tmp, so `ensure_ready()` returned without ever applying the mount.
    Checking only the mount *source* is no better: `/var/tmp:/scratch`
    shares the source while leaving host temp files unreachable at the
    container's /var/tmp.
    """

    def test_exact_mount_is_accepted(self):
        mounts = [{"Source": "/var/tmp", "Destination": "/var/tmp", "RW": True}]
        assert DockerComposeRuntime._mount_provides(mounts, "/var/tmp", "/var/tmp")

    def test_source_only_decoy_is_rejected(self):
        """The case a source-only check would wave through."""
        mounts = [{"Source": "/var/tmp", "Destination": "/scratch", "RW": True}]
        assert not DockerComposeRuntime._mount_provides(
            mounts, "/var/tmp", "/var/tmp")

    def test_covering_parent_mount_counts(self):
        mounts = [{"Source": "/var", "Destination": "/var", "RW": True}]
        assert DockerComposeRuntime._mount_provides(mounts, "/var/tmp", "/var/tmp")

    def test_more_specific_mount_shadows_its_parent(self):
        """A narrower mount with a different source hides the parent, so the
        parent must not be allowed to vouch for the path."""
        mounts = [
            {"Source": "/var", "Destination": "/var", "RW": True},
            {"Source": "/somewhere/else", "Destination": "/var/tmp", "RW": True},
        ]
        assert not DockerComposeRuntime._mount_provides(
            mounts, "/var/tmp", "/var/tmp")

    def test_read_only_mount_is_rejected_when_writable_required(self):
        mounts = [{"Source": "/var/tmp", "Destination": "/var/tmp", "RW": False}]
        assert not DockerComposeRuntime._mount_provides(
            mounts, "/var/tmp", "/var/tmp")
        assert DockerComposeRuntime._mount_provides(
            mounts, "/var/tmp", "/var/tmp", require_writable=False)

    def test_missing_mount_is_rejected(self):
        assert not DockerComposeRuntime._mount_provides([], "/var/tmp", "/var/tmp")

    def test_nested_path_maps_through_a_parent(self):
        mounts = [{"Source": "/host/ws", "Destination": "/ws", "RW": True}]
        assert DockerComposeRuntime._mount_provides(
            mounts, "/host/ws/vm1", "/ws/vm1")
        assert not DockerComposeRuntime._mount_provides(
            mounts, "/host/other/vm1", "/ws/vm1")


class TestContainerMountsIsUnknownNotEmpty:
    """A failed inspection must never read as "nothing is mounted"."""

    @patch("invoke.run")
    def test_failed_inspect_returns_none(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        mock_run.return_value = MagicMock(ok=False, stdout="")
        assert rt._container_mounts() is None

    @patch("invoke.run")
    def test_unparsable_output_returns_none(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        mock_run.return_value = MagicMock(ok=True, stdout="not json")
        assert rt._container_mounts() is None

    @patch("invoke.run")
    def test_empty_mount_list_is_a_real_answer(self, mock_run):
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        mock_run.return_value = MagicMock(ok=True, stdout="[]")
        assert rt._container_mounts() == []


class TestMountDedupKey:
    """#164 FBN-17 — deduping on the source alone would suppress the very
    mount being added."""

    def test_read_only_declaration_is_refused_up_front(self):
        rt = DockerComposeRuntime(config={"project_dir": "/p"})
        with pytest.raises(ProvisionError, match="read-only"):
            rt._mounts_to_add(["/var/tmp:/var/tmp:ro"],
                              [("/var/tmp", "/var/tmp")])

    def test_a_destination_taken_by_another_source_is_refused(self):
        """docker rejects duplicate destinations, so appending cannot fix
        this — say so before anything is stopped."""
        rt = DockerComposeRuntime(config={"project_dir": "/p"})
        with pytest.raises(ProvisionError, match="already bound"):
            rt._mounts_to_add(["/elsewhere:/var/tmp"],
                              [("/var/tmp", "/var/tmp")])

    def test_writable_declaration_needs_no_addition(self):
        rt = DockerComposeRuntime(config={"project_dir": "/p"})
        assert rt._mounts_to_add(["/var/tmp:/var/tmp:rw"],
                                 [("/var/tmp", "/var/tmp")]) == []


class TestTempDirIsMounted:
    """#164 FBN-17 — the container bind-mounted the literal /tmp while every
    host-side temp file goes through tempfile, which honours TMPDIR. With
    TMPDIR outside the mounted project and workdirs, the XML written for
    `virsh define` was unreachable inside the container."""

    @staticmethod
    def _retempdir(monkeypatch, value):
        """Point TMPDIR at *value* and clear tempfile's per-process cache.

        gettempdir() memoises into tempfile.tempdir on first use, which is
        right for a short-lived CLI but hides an in-process env change.
        """
        import tempfile as _tempfile
        monkeypatch.setenv("TMPDIR", value)
        monkeypatch.setattr(_tempfile, "tempdir", None)

    def test_tmpdir_outside_the_project_is_mounted(self, tmp_path, monkeypatch):
        self._retempdir(monkeypatch, str(tmp_path))
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        dirs = rt._collect_bind_mount_dirs("/srv/project")
        assert str(tmp_path) in dirs

    def test_literal_tmp_is_still_mounted(self, monkeypatch):
        import tempfile as _tempfile
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.setattr(_tempfile, "tempdir", None)
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        assert "/tmp" in rt._collect_bind_mount_dirs("/srv/project")

    def test_no_duplicate_when_tmpdir_is_tmp(self, monkeypatch):
        self._retempdir(monkeypatch, "/tmp")
        rt = DockerComposeRuntime(config={"runtime_container": "ctr1"})
        dirs = rt._collect_bind_mount_dirs("/srv/project")
        assert dirs.count("/tmp") == 1


@needs_bash
class TestTheContainersDefaultNetwork:
    """
    entrypoint.sh starts libvirt's default network when ``virsh net-info``
    says it is inactive. In a container set to German virsh said ``Aktiv:
    nein``, and the network was left down. It reads net-info in English now.
    """

    def _start(self, tmp_path, active, start_code=0):
        """Run start_default_network in a container set to German; return
        its exit code and the virsh calls, each ``LC_ALL|LANGUAGE|args``."""
        bindir = tmp_path / "bin"
        log = german_virsh(bindir, {"net-info": net_info(active),
                                    "net-start": ("", "", start_code)})
        script = (_entrypoint_function("start_default_network")
                  + "start_default_network\n")
        proc = subprocess.run(["bash", "-c", script], timeout=60,
                              capture_output=True, text=True,
                              env=german_host_env(bindir))
        return proc.returncode, log.read_text().splitlines()

    def test_an_inactive_network_is_started_in_a_container_set_to_german(
            self, tmp_path):
        assert self._start(tmp_path, active=False) == (0, [
            "C.UTF-8||net-info default",
            "unset|de_DE:de|net-start default"])

    def test_an_active_network_is_left_alone(self, tmp_path):
        assert self._start(tmp_path, active=True) == (0, [
            "C.UTF-8||net-info default",
            "unset|de_DE:de|net-info default"])

    def test_a_start_that_fails_is_reported(self, tmp_path):
        code, calls = self._start(tmp_path, active=False, start_code=1)
        assert (code, calls[-1]) == (1, "unset|de_DE:de|net-start default")


#: what entrypoint.sh's network block is given in each case: virsh's answers
#: to net-info, net-define and net-start, as (english, german, exit code)
_ABSENT = ("", "", 1)
_DONE = ("", "", 0)
_FAILED = ("", "", 1)
NET_INFO_ASKED = ["C.UTF-8||net-info default"]
STATUS_ASKED = ["unset|de_DE:de|net-info default"]
STARTED = ["unset|de_DE:de|net-start default"]
DEFINED = ["unset|de_DE:de|net-define /etc/libvirt/qemu/networks/default.xml"]


@needs_bash
class TestTheEntrypointsNetworkBlock:
    """
    entrypoint.sh's network block run as the file has it: from its heading
    to the ``wait`` on supervisord, under the file's own ``set`` options, in
    a container set to German. The function is tested on its own above;
    this is what catches its call being dropped, or a failure that is not
    caught and, under ``set -e``, exits the container: the restart loop of
    #205. The ``wait`` is replaced by a marker the block must reach.
    """

    HEADING = "# Start the default network if not already active.\n"
    END = "wait $SUPERVISOR_PID\n"
    REACHED = "entrypoint: on to the wait for supervisord"

    def _block(self):
        text = (DOCKER_DIR / "entrypoint.sh").read_text()
        assert text.count(self.HEADING) == 1 and text.count(self.END) == 1
        start, end = text.index(self.HEADING), text.index(self.END)
        assert start < end
        options = [line for line in text[:start].splitlines()
                   if line.startswith("set ")]
        return ("\n".join(options) + "\n" + text[start:end]
                + f"echo '{self.REACHED}'\n")

    @pytest.mark.parametrize("answers, calls, ready", [
        ({"net-info": net_info(active=False), "net-start": _DONE},
         NET_INFO_ASKED + STARTED, True),
        ({"net-info": net_info(active=False), "net-start": _FAILED},
         NET_INFO_ASKED + STARTED, False),
        ({"net-info": _ABSENT, "net-define": _DONE, "net-start": _DONE},
         NET_INFO_ASKED + STATUS_ASKED + DEFINED + STARTED, True),
        ({"net-info": _ABSENT, "net-define": _FAILED},
         NET_INFO_ASKED + STATUS_ASKED + DEFINED, False),
        ({"net-info": net_info(active=True)},
         NET_INFO_ASKED + STATUS_ASKED, True),
    ], ids=["inactive: started", "inactive: the start fails",
            "absent: defined and started", "absent: the define fails",
            "active: left alone"])
    def test_the_block_as_the_file_has_it(self, tmp_path, answers, calls,
                                          ready):
        bindir = tmp_path / "bin"
        log = german_virsh(bindir, answers)
        proc = subprocess.run(["bash", "-c", self._block()], timeout=60,
                              capture_output=True, text=True,
                              env=german_host_env(bindir))

        said = (proc.returncode, proc.stdout, proc.stderr)
        assert proc.returncode == 0, said
        assert proc.stdout.splitlines()[-1] == self.REACHED, said
        assert log.read_text().splitlines() == calls
        assert ("libvirt is ready." in proc.stdout) is ready, said
        assert ("ERROR: libvirt's default network could not be defined or "
                "started" in proc.stderr) is not ready, said
