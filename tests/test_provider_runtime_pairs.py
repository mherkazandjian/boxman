"""
What boxman does for each provider under each runtime.

Runtime and provider are two axes that share a name: the runtime is *where*
commands run (``local``, or ``docker-compose``, also spelled ``docker``),
the provider *what* a cluster is made of (``libvirt``, ``docker-compose``,
``virtualbox``). These tests pin what each pair does today, mostly through
``main()`` with a project of its own in ``tmp_path``:

* which sessions are built, with what, and which pairs are refused;
* what the runtime is told about the project, verb by verb;
* the runtime used when none is named, and the default ``boxman.yml``;
* what a config version accepts from each provider;
* the checks that go by the runtime's name alone.

Nothing here reaches docker or libvirt: the docker runtime's start-up and
the session factory are replaced, and the verb itself is a recorder.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from boxman.exceptions import ConfigError
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.commands import LibVirtCommandBase
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.scripts import app
from boxman.scripts.app import main
from conftest import make_bare_manager
from fakes.sessions import session_double
from fakes.shell_doubles import answered_by

LIBVIRT = """
project: pairs
provider:
  libvirt:
    use_sudo: false
workspace:
  path: {ws}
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

VIRTUALBOX = LIBVIRT.replace("  libvirt:\n", "  virtualbox:\n")

#: a provider nothing registers
WARPDRIVE = LIBVIRT.replace("  libvirt:\n", "  warpdrive:\n")

COMPOSE = """
version: '2.0'
project: pairs
provider:
  docker-compose: {{}}
workspace:
  path: {ws}
clusters:
  svc:
    workdir: {ws}/svc
    boxes:
      web:
        image: debian:12
"""

#: libvirt VMs and a cluster of containers in one project
MIXED = """
version: '2.0'
project: pairs
provider:
  libvirt:
    use_sudo: false
workspace:
  path: {ws}
clusters:
  c1:
    workdir: {ws}/c1
    boxes:
      vm01:
        hostname: vm01
  svc:
    provider: docker-compose
    workdir: {ws}/svc
    boxes:
      web:
        image: debian:12
"""

COMPOSE_REFUSED = (
    "the docker-compose provider requires runtime 'local' (got '{runtime}'). "
    "The 'docker-compose' runtime is libvirt-in-a-container — a different "
    "setting; see doc/docker-compose-provider/config-schema.md.")
VIRTUALBOX_REFUSED = (
    "the 'virtualbox' provider only supports the 'local' runtime, but the "
    "resolved runtime is '{runtime}'. Remove the --runtime flag / the "
    "'runtime:' setting in boxman.yml, or set it to 'local'.")

#: how a run names its runtime: the flag, what boxman.yml says, the name as
#: boxman keeps it, and the name the runtime itself goes by
RUNTIMES = {
    "flag local": (["--runtime", "local"], "runtime: docker\n", "local", "local"),
    "flag docker": (["--runtime", "docker"], "runtime: local\n",
                    "docker", "docker-compose"),
    "flag docker-compose": (["--runtime", "docker-compose"], "runtime: local\n",
                            "docker-compose", "docker-compose"),
    "boxman.yml local": ([], "runtime: local\n", "local", "local"),
    "boxman.yml docker": ([], "runtime: docker\n", "docker", "docker-compose"),
    "boxman.yml docker-compose": ([], "runtime: docker-compose\n",
                                  "docker-compose", "docker-compose"),
    "not named": ([], "ssh: {}\n", "local", "local"),
}
LOCAL = [name for name, spec in RUNTIMES.items() if spec[3] == "local"]
DOCKER = [name for name, spec in RUNTIMES.items() if spec[3] != "local"]


class _Errors(logging.Handler):
    """Every message boxman logs at ERROR, as the user is shown them."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Run:
    """
    One run of the CLI on a project in *tmp_path*, up to the verb.

    *handler* is the manager method the verb dispatches to. It is replaced by
    a recorder, which notes what the runtime holds when the verb would start.
    The session factory is replaced too, unless *real_sessions* is set, and
    notes each provider it is asked for and the provider block it is given.
    """

    def __init__(self, tmp_path: Path, conf: str, argv: list[str],
                 handler: str, runtime: str = "boxman.yml local",
                 real_sessions: bool = False) -> None:
        flags, boxman_yml, _typed, _name = RUNTIMES[runtime]
        self.workspace = tmp_path / "ws"
        conf_path = tmp_path / "conf.yml"
        conf_path.write_text(conf.format(ws=self.workspace))
        app_conf = tmp_path / "boxman.yml"
        app_conf.write_text(boxman_yml)

        self.code = 0
        #: (provider type, its block of the config the session got)
        self.built: list[tuple[str, dict]] = []
        #: what the verb found, or None when the run ended before the verb
        self.reached: types.SimpleNamespace | None = None

        def build(provider_type, config):
            self.built.append((provider_type, dict(config["provider"][provider_type])))
            return MagicMock()

        def verb(manager, *args, **kwargs):
            runtime_instance = manager.runtime_instance
            self.reached = types.SimpleNamespace(
                typed=manager.runtime,
                kind=type(runtime_instance).__name__,
                name=runtime_instance.name,
                # what was set on the runtime, whatever it is
                held={key: value for key, value in vars(runtime_instance).items()
                      if key not in ("config", "logger", "compose_file",
                                     "ready_timeout", "_state_migrated_this_run")})

        seen = _Errors()
        logger = logging.getLogger("boxman")
        level = logger.level
        logger.addHandler(seen)
        collect_workdirs = BoxmanManager.collect_workdirs
        sessions = (contextlib.nullcontext() if real_sessions else
                    patch("boxman.scripts.app.create_session", side_effect=build))
        try:
            with patch.object(sys, "argv", [
                     "boxman", "--conf", str(conf_path),
                     "--boxman-conf", str(app_conf), *flags, *argv]), \
                 patch.object(DockerComposeRuntime, "ensure_ready",
                              autospec=True) as ensure_ready, \
                 patch.object(BoxmanManager, "prepare_runtime_workdirs",
                              autospec=True) as prepare, \
                 patch.object(BoxmanManager, "collect_workdirs", autospec=True,
                              side_effect=collect_workdirs) as collect, \
                 sessions, \
                 patch.object(BoxmanManager, handler, autospec=True,
                              side_effect=verb):
                try:
                    main()
                except SystemExit as exc:
                    self.code = exc.code
        finally:
            logger.removeHandler(seen)
            # main() lowers the logger to ERROR on its way out
            logger.setLevel(level)
        self.errors = seen.lines
        #: how often the docker runtime was started
        self.started = ensure_ready.call_count
        #: the workdirs made ready for bind-mounting, per call
        self.prepared = [call.args[1] for call in prepare.call_args_list]
        self.collected = collect.call_count


def _ids(names):
    return [name.replace(" ", "-") for name in names]


# ---------------------------------------------------------------------------
# Which sessions are built, and which pairs are refused
# ---------------------------------------------------------------------------

class TestLibvirtRunsUnderEitherRuntime:

    @pytest.mark.parametrize("runtime", LOCAL, ids=_ids(LOCAL))
    def test_locally_the_session_is_told_local(self, tmp_path, runtime):
        run = Run(tmp_path, LIBVIRT, ["snapshot", "list"], "snapshot_list", runtime)
        assert (run.code, run.errors) == (0, [])
        assert run.built == [("libvirt", {
            "runtime": "local", "use_sudo": False,
            "sudo_skip_commands": [], "force_sudo_commands": []})]
        assert run.reached.kind == "LocalRuntime"

    @pytest.mark.parametrize("runtime", DOCKER, ids=_ids(DOCKER))
    def test_under_docker_it_is_told_the_runtimes_name_and_container(
            self, tmp_path, runtime):
        """Whichever way the runtime is spelled, the session gets the one
        name commands are wrapped by, and the project's container."""
        run = Run(tmp_path, LIBVIRT, ["snapshot", "list"], "snapshot_list", runtime)
        assert (run.code, run.errors) == (0, [])
        assert run.built == [("libvirt", {
            "runtime": "docker-compose",
            "runtime_container": "boxman-libvirt-pairs", "use_sudo": False,
            "sudo_skip_commands": [], "force_sudo_commands": []})]
        assert run.reached.kind == "DockerComposeRuntime"
        assert run.reached.name == "docker-compose"

    @pytest.mark.parametrize("runtime", list(RUNTIMES), ids=_ids(RUNTIMES))
    def test_boxman_keeps_the_runtimes_name_as_it_was_spelled(
            self, tmp_path, runtime):
        run = Run(tmp_path, LIBVIRT, ["snapshot", "list"], "snapshot_list", runtime)
        assert run.reached.typed == RUNTIMES[runtime][2]
        assert run.reached.name == RUNTIMES[runtime][3]


class TestTheComposeProviderNeedsTheLocalRuntime:

    @pytest.mark.parametrize("runtime", LOCAL, ids=_ids(LOCAL))
    def test_locally_its_session_is_built(self, tmp_path, runtime):
        run = Run(tmp_path, COMPOSE, ["snapshot", "list"], "snapshot_list", runtime)
        assert (run.code, run.errors) == (0, [])
        assert run.built == [("docker-compose", {
            "runtime": "local",
            "sudo_skip_commands": [], "force_sudo_commands": []})]

    @pytest.mark.parametrize("runtime", DOCKER, ids=_ids(DOCKER))
    def test_under_docker_it_is_refused_in_one_line_and_exit_2(
            self, tmp_path, runtime):
        run = Run(tmp_path, COMPOSE, ["snapshot", "list"], "snapshot_list", runtime)
        assert run.code == 2
        # the name is the one the user gave
        assert run.errors == [
            COMPOSE_REFUSED.format(runtime=RUNTIMES[runtime][2])]
        assert run.built == []
        assert run.reached is None

    @pytest.mark.parametrize("runtime", DOCKER, ids=_ids(DOCKER))
    def test_a_mixed_project_is_refused_at_its_compose_cluster(
            self, tmp_path, runtime):
        """Every provider is asked before any session is built: libvirt
        runs under it, the compose cluster's provider is refused."""
        run = Run(tmp_path, MIXED, ["snapshot", "list"], "snapshot_list", runtime)
        assert run.code == 2
        assert run.errors == [
            COMPOSE_REFUSED.format(runtime=RUNTIMES[runtime][2])]
        assert run.built == []

    def test_a_mixed_project_runs_locally(self, tmp_path):
        run = Run(tmp_path, MIXED, ["snapshot", "list"], "snapshot_list")
        assert (run.code, run.errors) == (0, [])
        assert [provider for provider, _block in run.built] == [
            "libvirt", "docker-compose"]


class TestVirtualBoxNeedsTheLocalRuntime:

    @pytest.mark.parametrize("runtime", LOCAL, ids=_ids(LOCAL))
    def test_locally_its_session_is_built(self, tmp_path, runtime):
        # a verb that needs no capability: the provider has none yet, and
        # one that does is refused once the session is built
        run = Run(tmp_path, VIRTUALBOX, ["down"], "down", runtime)
        assert (run.code, run.errors) == (0, [])
        assert run.built == [("virtualbox", {
            "runtime": "local", "use_sudo": False,
            "sudo_skip_commands": [], "force_sudo_commands": []})]

    @pytest.mark.parametrize("runtime", DOCKER, ids=_ids(DOCKER))
    def test_under_docker_it_is_refused_in_one_line_and_exit_2(
            self, tmp_path, runtime):
        run = Run(tmp_path, VIRTUALBOX, ["snapshot", "list"], "snapshot_list",
                  runtime)
        assert run.code == 2
        assert run.errors == [
            VIRTUALBOX_REFUSED.format(runtime=RUNTIMES[runtime][2])]
        assert run.built == []
        assert run.reached is None


class TestARefusalComesBeforeTheRuntimeIsStarted:
    """The runtime is bound, which does nothing, and the providers are
    looked at before it is given the workdirs or started: a refused pair
    had started the docker runtime by then."""

    @pytest.mark.parametrize("conf", [COMPOSE, VIRTUALBOX],
                             ids=["compose", "virtualbox"])
    def test_the_docker_runtime_was_not_started(self, tmp_path, conf):
        run = Run(tmp_path, conf, ["snapshot", "list"], "snapshot_list",
                  "flag docker")
        assert run.code == 2
        assert (run.started, run.collected, len(run.prepared)) == (0, 0, 0)


class TestAProviderNothingRegisters:

    @pytest.mark.parametrize("runtime", ["flag local", "flag docker"],
                             ids=["local", "docker"])
    def test_is_refused_by_the_registry_naming_the_ones_there_are(
            self, tmp_path, runtime):
        """Under either runtime: the runtime check does not trip over a
        provider it knows nothing of."""
        run = Run(tmp_path, WARPDRIVE, ["snapshot", "list"], "snapshot_list",
                  runtime, real_sessions=True)
        assert run.code == 2
        assert run.errors == [
            "unknown provider type: 'warpdrive' (supported: docker-compose, "
            "libvirt, virtualbox)"]
        assert run.reached is None


class TestAFactoryThatFails:

    def test_keeps_its_traceback(self, tmp_path):
        """Building a session ends the command in one line for a provider
        the registry does not know, and for nothing else: what else a
        provider's factory raises is a bug of boxman's, not a refusal."""
        with patch("boxman.scripts.app.create_session",
                   side_effect=NotImplementedError("a factory that breaks")), \
             pytest.raises(NotImplementedError, match="a factory that breaks"):
            Run(tmp_path, LIBVIRT, ["snapshot", "list"], "snapshot_list",
                real_sessions=True)


# ---------------------------------------------------------------------------
# What the runtime is told about the project
# ---------------------------------------------------------------------------

#: a verb, the manager method it dispatches to, and whether it may recreate
#: the runtime's container while guests run in it
MAIN_PATH = [
    (["snapshot", "list"], "snapshot_list", False),
    (["up"], "up", False),
    (["up", "--force"], "up", True),
    (["provision"], "provision", False),
    (["provision", "--force"], "provision", True),
    # the same --force, on verbs that do not ask to destroy a guest
    (["create-templates", "--force"], "create_templates", False),
    (["snapshot", "take", "--name", "s1", "--overwrite"], "snapshot_take", False),
    (["destroy-runtime", "-y"], "destroy_runtime", False),
    (["destroy", "-y"], "destroy", False),
]
#: verbs that set the runtime up themselves, or do without it
NOT_STARTED = {"destroy_runtime", "destroy"}
#: verbs that build no session
NO_SESSION = {"create_templates", "destroy_runtime"}


class TestWhatTheDockerRuntimeIsTold:

    @pytest.mark.parametrize("argv, handler, may_recreate", MAIN_PATH,
                             ids=[" ".join(row[0]) for row in MAIN_PATH])
    @pytest.mark.parametrize("runtime", ["flag docker", "boxman.yml docker-compose"],
                             ids=["docker", "docker-compose"])
    def test_the_project_its_workdirs_and_whether_it_may_be_recreated(
            self, tmp_path, runtime, argv, handler, may_recreate):
        run = Run(tmp_path, LIBVIRT, argv, handler, runtime)
        workdirs = [str(run.workspace), str(run.workspace / "c1")]
        assert (run.code, run.errors) == (0, [])
        assert run.reached.held == {
            "project_dir": str(tmp_path),
            "_project_name": "pairs",
            "workdirs": workdirs,
            "allow_recreate": may_recreate,
        }
        assert run.prepared == [workdirs]
        assert run.collected == 1
        assert run.started == (0 if handler in NOT_STARTED else 1)
        assert len(run.built) == (0 if handler in NO_SESSION else 1)

    @pytest.mark.parametrize("argv, handler", [
        (["ps"], "ps"), (["storage", "pools"], "storage_pools")],
        ids=["ps", "storage-pools"])
    @pytest.mark.parametrize("runtime", ["flag docker", "boxman.yml docker-compose"],
                             ids=["docker", "docker-compose"])
    def test_a_viewer_is_told_the_project_and_nothing_else(
            self, tmp_path, runtime, argv, handler):
        """``ps`` and ``storage pools`` only need the right container: no
        workdir is collected or made, and the runtime is not started."""
        run = Run(tmp_path, LIBVIRT, argv, handler, runtime)
        assert (run.code, run.errors) == (0, [])
        assert run.reached.held == {
            "project_dir": str(tmp_path),
            "_project_name": "pairs",
            "workdirs": [],
            "allow_recreate": False,
        }
        assert (run.started, run.collected, run.prepared, run.built) == (
            0, 0, [], [])

    def test_conf_tells_it_nothing(self, tmp_path):
        run = Run(tmp_path, LIBVIRT, ["conf"], "show_conf", "flag docker")
        assert (run.code, run.errors) == (0, [])
        assert run.reached.held == {
            "project_dir": None, "_project_name": None,
            "workdirs": [], "allow_recreate": False}


class TestTheLocalRuntimeIsToldNothing:

    @pytest.mark.parametrize("argv, handler", [
        *[(argv, handler) for argv, handler, _may in MAIN_PATH],
        (["ps"], "ps"), (["storage", "pools"], "storage_pools"),
        (["conf"], "show_conf")],
        ids=[" ".join(row[0]) for row in MAIN_PATH] + ["ps", "storage pools", "conf"])
    @pytest.mark.parametrize("runtime", ["flag local", "not named"],
                             ids=["local", "not-named"])
    def test_nothing_is_set_on_it_collected_or_made(
            self, tmp_path, runtime, argv, handler):
        run = Run(tmp_path, LIBVIRT, argv, handler, runtime)
        assert (run.code, run.errors) == (0, [])
        assert (run.reached.kind, run.reached.typed) == ("LocalRuntime", "local")
        assert run.reached.held == {}
        assert (run.started, run.collected, run.prepared) == (0, 0, [])
        assert not run.workspace.exists()


# ---------------------------------------------------------------------------
# The runtime used when none is named, and the default boxman.yml
# ---------------------------------------------------------------------------

class TestTheDefaultAppConfig:

    @pytest.fixture
    def tools(self, monkeypatch):
        """virsh and virt-install are installed, the other two are not."""
        found = {"virsh": "/opt/libvirt/bin/virsh",
                 "virt-install": "/opt/libvirt/bin/virt-install"}
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: found.get(name))

    def test_it_names_the_local_runtime_and_libvirts_tools(self, tools):
        assert app._default_boxman_config() == {
            "runtime": "local",
            "runtime_config": {"runtime_container": "boxman-libvirt-default"},
            "ssh": {"authorized_keys": []},
            "cache": {"enabled": True, "cache_dir": "~/.cache/boxman/images"},
            "providers": {
                "libvirt": {
                    "uri": "qemu:///system",
                    "use_sudo": False,
                    "verbose": False,
                    "virt_install_cmd": "/opt/libvirt/bin/virt-install",
                    "virt_clone_cmd": "virt-clone",
                    "virt_sysprep_cmd": "virt-sysprep",
                    "virt_sysprep_timeout": 300,
                    "virsh_cmd": "/opt/libvirt/bin/virsh",
                },
            },
        }

    def test_the_file_written_for_a_user_who_has_none(
            self, tools, tmp_path, monkeypatch):
        """Byte for byte: this file is the user's from then on."""
        monkeypatch.setenv("HOME", str(tmp_path))
        written = tmp_path / ".config" / "boxman" / "boxman.yml"
        config = app.load_boxman_config("~/.config/boxman/boxman.yml")
        assert config == app._default_boxman_config()
        assert written.read_text() == (
            "cache:\n"
            "  cache_dir: ~/.cache/boxman/images\n"
            "  enabled: true\n"
            "providers:\n"
            "  libvirt:\n"
            "    uri: qemu:///system\n"
            "    use_sudo: false\n"
            "    verbose: false\n"
            "    virsh_cmd: /opt/libvirt/bin/virsh\n"
            "    virt_clone_cmd: virt-clone\n"
            "    virt_install_cmd: /opt/libvirt/bin/virt-install\n"
            "    virt_sysprep_cmd: virt-sysprep\n"
            "    virt_sysprep_timeout: 300\n"
            "runtime: local\n"
            "runtime_config:\n"
            "  runtime_container: boxman-libvirt-default\n"
            "ssh:\n"
            "  authorized_keys: []\n")


# ---------------------------------------------------------------------------
# What a config version accepts from each provider
# ---------------------------------------------------------------------------

def _project(tmp_path: Path, version: str | None, provider: str, *keys: str,
             cluster_provider: str | None = None) -> str:
    """A conf.yml with one cluster, which has each of *keys* (``vms``,
    ``boxes``) with one entry."""
    lines = [f"version: '{version}'"] if version else []
    lines += ["project: pairs", "provider:", f"  {provider}: {{}}",
              "clusters:", "  c1:", f"    workdir: {tmp_path / 'ws'}"]
    if cluster_provider:
        lines.append(f"    provider: {cluster_provider}")
    for key in keys:
        lines += [f"    {key}:", "      n1: {}"]
    path = tmp_path / "conf.yml"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _refusal(path: str) -> str:
    with pytest.raises(ConfigError) as refused:
        BoxmanManager(config=path)
    return str(refused.value)


NEEDS_V2 = (
    "cluster 'c1' uses the docker-compose provider, which requires version: "
    "'2.0' (docker-compose clusters consume 'boxes:', ignored under v1.0). "
    "Add \"version: '2.0'\" to the config.")


class TestVersion1:

    @pytest.mark.parametrize("provider", ["libvirt", "virtualbox", "warpdrive"])
    def test_takes_vms_from_a_vm_provider_and_does_not_look_at_its_name(
            self, tmp_path, provider):
        manager = BoxmanManager(config=_project(tmp_path, None, provider, "vms"))
        assert manager.config["clusters"]["c1"]["vms"] == {"n1": {}}

    @pytest.mark.parametrize("version", [None, "1.0"], ids=["unversioned", "1.0"])
    @pytest.mark.parametrize("keys", [("boxes",), ("vms",), ()],
                             ids=["boxes", "vms", "neither"])
    def test_refuses_the_compose_provider(self, tmp_path, version, keys):
        assert _refusal(_project(
            tmp_path, version, "docker-compose", *keys)) == NEEDS_V2

    def test_refuses_it_for_one_cluster_of_a_libvirt_project_too(self, tmp_path):
        assert _refusal(_project(
            tmp_path, None, "libvirt", "boxes",
            cluster_provider="docker-compose")) == NEEDS_V2

    def test_the_refusal_is_one_line_and_exit_2_at_the_cli(self, tmp_path):
        conf = _project(tmp_path, None, "docker-compose", "boxes")
        seen = _Errors()
        logger = logging.getLogger("boxman")
        level = logger.level
        logger.addHandler(seen)
        try:
            with patch.object(sys, "argv", ["boxman", "--conf", conf, "ps"]), \
                 pytest.raises(SystemExit) as ended:
                main()
        finally:
            logger.removeHandler(seen)
            logger.setLevel(level)
        assert ended.value.code == 2
        assert seen.lines == [NEEDS_V2]


class TestVersion2:

    def test_libvirt_takes_boxes_as_its_vms(self, tmp_path):
        manager = BoxmanManager(config=_project(tmp_path, "2.0", "libvirt", "boxes"))
        assert manager.config["clusters"]["c1"]["vms"] == {"n1": {}}
        assert "boxes" not in manager.config["clusters"]["c1"]

    def test_libvirt_still_takes_vms_and_says_boxes_is_preferred(
            self, tmp_path, captured_logs):
        manager = BoxmanManager(config=_project(tmp_path, "2.0", "libvirt", "vms"))
        assert manager.config["clusters"]["c1"]["vms"] == {"n1": {}}
        assert [record.getMessage() for record in captured_logs.records
                if record.levelno == logging.WARNING] == [
            "cluster 'c1' uses the legacy 'vms:' key under version: '2.0' — "
            "'boxes:' is the preferred generic key. 'vms:' remains accepted."]

    def test_libvirt_refuses_both(self, tmp_path):
        assert _refusal(_project(tmp_path, "2.0", "libvirt", "boxes", "vms")) == (
            "cluster 'c1' declares both 'boxes:' and 'vms:' — use one "
            "(prefer 'boxes:' in v2.0).")

    def test_compose_keeps_its_boxes(self, tmp_path):
        manager = BoxmanManager(config=_project(
            tmp_path, "2.0", "docker-compose", "boxes"))
        assert manager.config["clusters"]["c1"]["boxes"] == {"n1": {}}
        assert "vms" not in manager.config["clusters"]["c1"]

    @pytest.mark.parametrize("keys", [("vms",), ("boxes", "vms")],
                             ids=["vms", "both"])
    def test_compose_refuses_vms(self, tmp_path, keys):
        assert _refusal(_project(tmp_path, "2.0", "docker-compose", *keys)) == (
            "cluster 'c1' declares 'vms:'; docker-compose clusters only "
            "support 'boxes:'.")

    def test_the_clusters_own_provider_decides(self, tmp_path):
        """A compose cluster in a libvirt project is a compose cluster."""
        manager = BoxmanManager(config=_project(
            tmp_path, "2.0", "libvirt", "boxes",
            cluster_provider="docker-compose"))
        assert "boxes" in manager.config["clusters"]["c1"]
        assert _refusal(_project(
            tmp_path, "2.0", "libvirt", "vms",
            cluster_provider="docker-compose")) == (
            "cluster 'c1' declares 'vms:'; docker-compose clusters only "
            "support 'boxes:'.")

    @pytest.mark.parametrize("keys", [("vms",), ("boxes",)], ids=["vms", "boxes"])
    def test_virtualbox_is_not_wired_for_it_yet(self, tmp_path, keys):
        assert _refusal(_project(tmp_path, "2.0", "virtualbox", *keys)) == (
            "cluster 'c1': provider 'virtualbox' is not supported under config "
            "version '2.0' yet — use version: '1.0' with 'vms:' for "
            "'virtualbox' clusters.")

    def test_a_provider_nothing_registers_is_refused_naming_the_ones_there_are(
            self, tmp_path):
        assert _refusal(_project(tmp_path, "2.0", "warpdrive", "boxes")) == (
            "cluster 'c1': unknown provider 'warpdrive' (known: docker-compose, "
            "libvirt, virtualbox).")


# ---------------------------------------------------------------------------
# Checks that go by the runtime's name
# ---------------------------------------------------------------------------

#: a runtime name as boxman keeps it, and whether commands under it see this
#: host's files. ``remote`` is no runtime of boxman's: a name it does not
#: know is not taken for the local one.
BY_NAME = [("local", True), ("docker", False), ("docker-compose", False),
           ("remote", False)]


def _named(config: dict, runtime: str | None) -> BoxmanManager:
    """A bare manager whose runtime is *runtime*; None leaves it unset, as
    on a manager no command line has reached."""
    manager = make_bare_manager(config)
    manager.app_config = {}
    if runtime is not None:
        manager._runtime_name = runtime
    return manager


class TestAWindowsInstallNeedsThisHostsFiles:
    """The answer ISO is built on this host."""

    @staticmethod
    def _manager(tmp_path, runtime):
        return _named({
            "project": "pairs",
            "isos": {"winsrv": {"uri": "https://example.org/win.iso"}},
            "workspace": {"path": str(tmp_path / "ws")},
            "clusters": {"c1": {"workdir": str(tmp_path / "ws"), "vms": {
                "win01": {"os": "windows", "boot_order": ["cdrom", "hd"],
                          "cdroms": [{"name": "winsrv", "install_only": True}],
                          "admin_pass": "Qz7-pass"}}}},
        }, runtime)

    @pytest.mark.parametrize("runtime", ["local", None], ids=["local", "unset"])
    def test_locally_it_is_accepted(self, tmp_path, runtime):
        self._manager(tmp_path, runtime).validate_guest_os_config()

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose", "remote"])
    def test_under_any_other_runtime_it_is_refused(self, tmp_path, runtime):
        with pytest.raises(ConfigError) as refused:
            self._manager(tmp_path, runtime).validate_guest_os_config()
        assert str(refused.value).endswith(
            "c1.vms.win01: an unattended install needs the local runtime "
            "(the answer ISO is built on this host)")


class TestIsoBootNeedsThisHostsFiles:

    @pytest.mark.parametrize("runtime", ["local", None], ids=["local", "unset"])
    def test_locally_it_is_accepted(self, runtime):
        _named({}, runtime)._refuse_iso_boot_under_container_runtime()

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose", "remote"])
    def test_under_any_other_runtime_it_is_refused_by_the_name_given(
            self, runtime):
        with pytest.raises(ConfigError) as refused:
            _named({}, runtime)._refuse_iso_boot_under_container_runtime()
        assert str(refused.value) == (
            f"ISO boot ('isos:') is not yet supported under the '{runtime}' "
            f"runtime; use the local runtime (the downloaded ISO is not "
            f"visible inside the libvirt container).")


class TestAWorkdirIsAlsoMadeWhereCommandsRun:

    @pytest.mark.parametrize("runtime, shares_files", BY_NAME,
                             ids=[name for name, _shares in BY_NAME])
    def test_and_marked_with_the_runtimes_name_as_spelled(
            self, tmp_path, fake_shell, runtime, shares_files):
        manager = BoxmanManager()
        manager.logger = MagicMock()
        manager.runtime = runtime
        manager._runtime_instance = types.SimpleNamespace(
            wrap_command=lambda command: f"IN-RUNTIME {command}")
        ran: list[str] = []

        def run(command, **kwargs):
            ran.append(command)
            return types.SimpleNamespace(ok=True, stderr="")

        answered_by(fake_shell, run)
        workdir = tmp_path / "wd"

        manager._ensure_writable_dir(str(workdir))

        assert workdir.is_dir()
        assert ran == ([] if shares_files
                       else [f"IN-RUNTIME mkdir -p '{workdir}'"])
        # what a later run reads to tell whose workdir this is
        assert (workdir / ".boxman-runtime").read_text() == f"{runtime}\n"


class TestSharedBridgesAreMadeOnTheHost:

    @staticmethod
    def _manager(runtime):
        manager = _named({"shared_networks": {"lab": {"bridge": "br_lab"}}}, runtime)
        manager._provider = session_double()
        manager._provider.provider_config = {"use_sudo": True}
        return manager

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose"])
    def test_under_the_docker_runtime_they_are_refused(self, runtime):
        with patch("boxman.manager_parts.netlab.shared_bridges.ensure") as ensure:
            with pytest.raises(ConfigError) as refused:
                self._manager(runtime).ensure_shared_bridges()
        assert str(refused.value) == (
            "shared_networks is not supported with the docker runtime: the 1 "
            "declared bridge(s) would be created on the host, while the VMs "
            "run in the runtime container's network namespace and cannot see "
            "them. Use `--runtime local`, or drop the shared_networks block.")
        ensure.assert_not_called()

    @pytest.mark.parametrize("runtime", ["local", "remote"])
    def test_under_any_other_name_they_are_made(self, runtime):
        with patch("boxman.manager_parts.netlab.shared_bridges.ensure") as ensure:
            self._manager(runtime).ensure_shared_bridges()
        ensure.assert_called_once_with({"lab": {"bridge": "br_lab"}})


class TestWhoACommandRunsAs:
    """Under the docker runtime every command is ``docker exec --user root``;
    anywhere else it runs as the boxman process."""

    @staticmethod
    def _command(runtime):
        config = {"use_sudo": False}
        if runtime is not None:
            config["runtime"] = runtime
        return LibVirtCommandBase(provider_config=config)

    @pytest.mark.parametrize("euid", [0, 1000], ids=["root", "user"])
    def test_under_the_docker_runtime_it_is_root(self, monkeypatch, euid):
        monkeypatch.setattr(os, "geteuid", lambda: euid)
        command = self._command("docker-compose")
        assert command._runs_as_root() is True
        assert command._privileged_needs_sudo("iptables -L") is False

    # ``docker`` is how a user spells the runtime, not what a session is
    # given: in a provider config it is a name like any other
    @pytest.mark.parametrize("runtime", ["local", None, "docker", "remote"],
                             ids=["local", "unset", "docker", "remote"])
    @pytest.mark.parametrize("euid", [0, 1000], ids=["root", "user"])
    def test_anywhere_else_it_is_whoever_runs_boxman(
            self, monkeypatch, runtime, euid):
        monkeypatch.setattr(os, "geteuid", lambda: euid)
        command = self._command(runtime)
        assert command._runs_as_root() is (euid == 0)
        assert command._privileged_needs_sudo("iptables -L") is (euid != 0)
