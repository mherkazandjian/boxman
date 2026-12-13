"""
What a user sees when a project names the VirtualBox provider.

The provider is registered, and its config block is read, but none of its
operations is built yet. These tests run the CLI as a user does (through
``main()``, with a project and a ``boxman.yml`` of their own in ``tmp_path``)
and pin what comes back:

* a verb that needs the provider ends as **one line and exit 2**, naming the
  provider and the operation it could not do;
* a verb that needs a capability (snapshots, storage, update), of which the
  provider has none yet, ends as one line and exit 2 before it starts, naming
  the capability;
* a runtime other than ``local`` is refused before the provider is built;
* the ``provider: virtualbox`` block is accepted, and verbs that never reach
  the provider work.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from boxman.manager import BoxmanManager
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.scripts.app import main

pytestmark = pytest.mark.unit

CONF = """
project: vbx
provider:
  virtualbox:
    use_sudo: false
clusters:
  c1:
    workdir: {workspace}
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

#: the line a refused operation ends in
REFUSAL = ("VirtualBox provider: {operation} lands in Phase {phase} — the "
           "virtualbox provider is Phase 1 (config surface only, "
           "non-functional)")


class _Errors(logging.Handler):
    """Every message boxman logs at ERROR, as the user is shown them."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Run:
    """One run of the CLI on a VirtualBox project in *tmp_path*."""

    def __init__(self, tmp_path: Path, capsys, argv: list[str],
                 boxman_yml: str = "runtime: local\n",
                 project: str = CONF) -> None:
        conf = tmp_path / "conf.yml"
        conf.write_text(project.format(workspace=tmp_path / "ws"))
        app_conf = tmp_path / "boxman.yml"
        app_conf.write_text(boxman_yml)
        seen = _Errors()
        logger = logging.getLogger("boxman")
        level = logger.level
        logger.addHandler(seen)
        self.code = 0
        try:
            with patch.object(sys, "argv", [
                    "boxman", "--conf", str(conf),
                    "--boxman-conf", str(app_conf), *argv]):
                try:
                    main()
                except SystemExit as exc:
                    self.code = exc.code
        finally:
            logger.removeHandler(seen)
            # main() lowers the logger to ERROR on its way out
            logger.setLevel(level)
        self.errors = seen.lines
        captured = capsys.readouterr()
        self.stdout, self.stderr = captured.out, captured.err


#: a verb, and the operation of the provider it is refused at
REFUSED = [
    (["up"], "define_network", 3),
    (["provision"], "define_network", 3),
    (["control", "start"], "start_vm", 2),
    (["control", "start", "--restore"], "restore_vm", 2),
    (["control", "suspend"], "suspend_vm", 2),
    (["control", "resume"], "resume_vm", 2),
    (["control", "save"], "save_vm", 2),
    (["import-image", "--provider", "virtualbox",
      "--uri", "file:///nowhere/manifest.json", "--name", "x"],
     "import_image", 5),
]


#: a verb as it is typed, the arguments it is given here, and the capability
#: it needs: refused for the provider, which has none yet, before it starts
NEEDS = [
    ("snapshot take", ["--name", "s1"], "snapshots"),
    ("snapshot list", [], "snapshots"),
    ("snapshot log", [], "snapshot-chains"),
    ("snapshot restore", ["--name", "s1"], "snapshots"),
    ("snapshot delete", ["--name", "s1"], "snapshots"),
    ("restore", [], "snapshots"),
    ("storage df", [], "storage"),
    ("storage trim", [], "storage"),
    ("storage optimize", [], "storage"),
    ("storage compress-snapshots", [], "storage"),
    ("update", [], "update"),
    ("update", ["--dry-run"], "update"),
    # it ended at the session's set_boot_order, a Phase 2 stub
    ("pxe-boot", ["--vm", "x"], "install-media"),
    ("control finish-install", [], "install-media"),
]


class TestAVerbThatNeedsTheProvider:

    @pytest.mark.parametrize("argv, operation, phase", REFUSED,
                             ids=[" ".join(r[0][:3]) for r in REFUSED])
    def test_ends_as_one_line_and_exit_2(self, tmp_path, capsys,
                                         argv, operation, phase):
        run = Run(tmp_path, capsys, argv)
        assert run.code == 2
        assert run.errors == [REFUSAL.format(operation=operation, phase=phase)]
        assert "\n" not in run.errors[0]
        assert "Traceback" not in run.stdout + run.stderr

    @pytest.mark.parametrize("typed, more, capability", NEEDS,
                             ids=[" ".join([r[0], *r[1][:1]]) for r in NEEDS])
    def test_one_that_needs_a_capability_ends_before_it_starts(
            self, tmp_path, capsys, fake_shell, typed, more, capability):
        """No answer is given to the fake shell: it runs no command.
        ``update`` used to define a libvirt storage pool first, and
        ``update --dry-run`` to print a plan nothing could carry out."""
        run = Run(tmp_path, capsys, [*typed.split(), *more])
        assert run.code == 2
        assert run.errors == [
            f"'{typed}' needs {capability}, which no selected cluster has "
            f"(c1: virtualbox)"]
        assert "Traceback" not in run.stdout + run.stderr
        assert fake_shell.calls == []

    @pytest.mark.parametrize("argv", [["up"], ["provision"]],
                             ids=["up", "provision"])
    def test_a_template_it_clones_from_is_not_asked_of_it(
            self, tmp_path, capsys, argv):
        """The provider builds no images yet, so its session is not asked
        whether the template its cluster clones from exists: the run ends
        where it ends with no template declared. It used to end at
        vm_exists, a Phase 2 stub, asked because the session had one."""
        project = CONF + "templates:\n  tpl:\n    name: some-template\n"
        run = Run(tmp_path, capsys, argv, project=project)
        assert run.code == 2
        assert run.errors == [REFUSAL.format(operation="define_network",
                                             phase=3)]

    def test_deprovision_names_each_operation_it_could_not_do(
            self, tmp_path, capsys):
        """Its teardowns run as workers, which report what stopped them; the
        command then says so once, and exits 2."""
        run = Run(tmp_path, capsys, ["deprovision"])
        assert run.code == 2
        assert "Traceback" not in run.stdout + run.stderr
        last = run.errors[-1]
        assert last.startswith("deprovision did not complete — VMs: c1/vm01: ")
        assert "\n" not in last
        for refused in ("VirtualBox provider: vm_storage_devices lands in Phase 2",
                        "VirtualBox provider: remove_network lands in Phase 3"):
            assert refused in last
            assert any(refused in line for line in run.errors[:-1])


class TestARuntimeOtherThanLocal:
    """VBoxManage runs on the host, so any other runtime is refused, by name,
    before the provider's session is built."""

    @pytest.mark.parametrize("argv, boxman_yml, named", [
        (["--runtime", "docker", "up"], "runtime: local\n", "docker"),
        (["--runtime", "docker-compose", "up"], "runtime: local\n",
         "docker-compose"),
        (["up"], "runtime: docker\n", "docker"),
    ], ids=["flag-docker", "flag-docker-compose", "boxman-yml"])
    def test_is_refused_in_one_line_and_exit_2(self, tmp_path, capsys,
                                               argv, boxman_yml, named):
        # the docker runtime is brought up before the provider is looked at;
        # that is not what is under test, and must not reach docker here
        with patch.object(DockerComposeRuntime, "ensure_ready"), \
             patch.object(BoxmanManager, "prepare_runtime_workdirs"), \
             patch("boxman.scripts.app.create_session") as built:
            run = Run(tmp_path, capsys, argv, boxman_yml)
        assert run.code == 2
        assert run.errors == [
            f"the 'virtualbox' provider only supports the 'local' runtime, "
            f"but the resolved runtime is '{named}'. Remove the --runtime "
            f"flag / the 'runtime:' setting in boxman.yml, or set it to "
            f"'local'."]
        built.assert_not_called()


class TestTheConfigBlockIsAccepted:

    def test_conf_shows_the_block_merged_with_boxman_yml(self, tmp_path, capsys):
        run = Run(tmp_path, capsys, ["conf"],
                  "runtime: local\n"
                  "providers:\n"
                  "  virtualbox:\n"
                  "    vboxmanage_cmd: vbm\n"
                  "    use_sudo: true\n")
        assert (run.code, run.errors) == (0, [])
        provider_block = run.stdout.split("Rendered config")[0]
        # boxman.yml gives the default; the project's own setting wins
        assert "  vboxmanage_cmd: vbm\n" in provider_block
        assert "  use_sudo: False\n" in provider_block
        assert "  runtime: local\n" in provider_block
        assert "  virtualbox:\n    use_sudo: false\n" in run.stdout

    def test_ps_lists_the_vms_under_their_provider(self, tmp_path, capsys):
        run = Run(tmp_path, capsys, ["ps"])
        assert (run.code, run.errors) == (0, [])
        row = [line.split() for line in run.stdout.splitlines()
               if "vm01" in line]
        assert row == [["0", "c1", "vm01", "virtualbox", "not", "created"]]

    @pytest.mark.parametrize("argv", [["run", "--list"], ["destroy", "-y"]],
                             ids=["run-list", "destroy"])
    def test_a_verb_that_never_reaches_the_provider_works(
            self, tmp_path, capsys, argv):
        run = Run(tmp_path, capsys, argv)
        assert (run.code, run.errors) == (0, [])
        assert "Traceback" not in run.stdout + run.stderr
