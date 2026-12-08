"""
What a user sees when a project names the VirtualBox provider.

The provider is registered, and its config block is read, but none of its
operations is built yet. These tests run the CLI as a user does (through
``main()``, with a project and a ``boxman.yml`` of their own in ``tmp_path``)
and pin what comes back:

* a verb that needs the provider ends as **one line and exit 2**, naming the
  provider and the operation it could not do;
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
          - network: mgmt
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
                 boxman_yml: str = "runtime: local\n") -> None:
        conf = tmp_path / "conf.yml"
        conf.write_text(CONF.format(workspace=tmp_path / "ws"))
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
    (["snapshot", "list"], "snapshot_list", 4),
    (["snapshot", "log"], "snapshot_log_data", 4),
    (["snapshot", "restore", "--name", "s1"], "validate_snapshot", 4),
    (["snapshot", "delete", "--name", "s1"], "snapshot_delete", 4),
    (["restore"], "get_latest_snapshot", 4),
    (["control", "start"], "start_vm", 2),
    (["control", "start", "--restore"], "restore_vm", 2),
    (["control", "suspend"], "suspend_vm", 2),
    (["control", "resume"], "resume_vm", 2),
    (["control", "save"], "save_vm", 2),
    (["storage", "df"], "storage", 6),
    (["storage", "trim"], "storage", 6),
    (["storage", "optimize"], "storage", 6),
    (["storage", "compress-snapshots"], "compress_snapshots_memory", 4),
    (["pxe-boot", "--vm", "x"], "set_boot_order", 2),
    (["import-image", "--provider", "virtualbox",
      "--uri", "file:///nowhere/manifest.json", "--name", "x"],
     "import_image", 5),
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

    def test_snapshot_take_says_so_for_the_vm_and_then_for_the_command(
            self, tmp_path, capsys):
        """The take runs as a worker, which reports what stopped it for its
        VM; the command then ends in the one line, like the others."""
        run = Run(tmp_path, capsys, ["snapshot", "take", "--name", "s1"])
        assert run.code == 2
        assert "Traceback" not in run.stdout + run.stderr
        for_the_vm, for_the_command = run.errors
        assert for_the_vm.startswith(
            "snapshot take failed for bprj__vbx__bprj_c1_vm01: ")
        assert "VirtualBox provider: snapshot_take lands in Phase 4" in for_the_vm
        assert for_the_command == REFUSAL.format(
            operation="validate_snapshot", phase=4)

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

    @pytest.mark.parametrize("argv", [["run", "--list"], ["destroy", "-y"],
                                      ["update", "--dry-run"]],
                             ids=["run-list", "destroy", "update-dry-run"])
    def test_a_verb_that_never_reaches_the_provider_works(
            self, tmp_path, capsys, argv):
        run = Run(tmp_path, capsys, argv)
        assert (run.code, run.errors) == (0, [])
        assert "Traceback" not in run.stdout + run.stderr
