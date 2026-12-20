"""Requested reports reach the CLI at default verbosity, without duplication."""

import io
import json
import logging
import os
import sys
from unittest.mock import MagicMock

import pytest

from boxman import log
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.session import LibVirtSession
from boxman.providers.libvirt.snapshot import SnapshotManager
from boxman.providers.libvirt.storage import StorageManager
from boxman.scripts import app
from test_libvirt_snapshot import _restoring, _result, _RevertingLibvirt

pytestmark = pytest.mark.unit

VM = "bprj__demo__bprj_c1_node01"


@pytest.fixture(params=[[], ["-v"], ["-vv"], ["-q"]],
                ids=["default", "verbose", "debug", "quiet"])
def cli(request, tmp_path, monkeypatch, capsys):
    """Real CLI setup/dispatch and logging; only provider I/O is substituted."""
    conf = tmp_path / "conf.yml"
    conf.write_text(
        "project: demo\nprovider:\n  libvirt:\n    use_sudo: false\n"
        f"clusters:\n  c1:\n    workdir: {tmp_path}\n"
        "    vms:\n      node01: {}\n")
    app_conf = tmp_path / "boxman.yml"
    app_conf.write_text("runtime: local\n")
    monkeypatch.delenv("BOXMAN_VERBOSITY", raising=False)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    monkeypatch.setattr(log, "handlers", [handler])
    previous_level = log.level

    def run(*args, expected_exit=0, stderr=False):
        """stdout; with *stderr*, ``(stdout, stderr)``, else stderr is empty."""
        handler.stream = sys.stdout
        monkeypatch.setattr(sys, "argv", [
            "boxman", "--conf", str(conf), "--boxman-conf", str(app_conf),
            *args, *request.param])
        if expected_exit:
            with pytest.raises(SystemExit) as exc:
                app.main()
            assert exc.value.code == expected_exit
        else:
            app.main()
        out, err = capsys.readouterr()
        if stderr:
            return out, err
        assert not err
        return out

    try:
        yield run, request.param == ["-q"]
    finally:
        log.setLevel(previous_level)


def _visible(out, quiet, *lines):
    if quiet:
        assert out == ""
    else:
        for line in lines:
            assert out.count(line) == 1, out


def _run_parallel(self, tasks, **kwargs):
    return {name: target(*args) for name, target, args in tasks}, {}


@pytest.mark.parametrize("state,notice,args", [
    ("shut off", "already shut off", ()),
    ("managedsave", "already saved", ()),
    ("paused", "already suspended", ("--suspend",)),
])
def test_down_reports_an_already_down_vm(cli, monkeypatch, state, notice, args):
    run, quiet = cli
    monkeypatch.setattr(BoxmanManager, "_get_vm_states", lambda self: {VM: state})
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    out = run("down", *args)
    _visible(out, quiet, notice, "infrastructure is down")


@pytest.mark.parametrize("args,method,line", [
    ((), "save_vm", "state saved"),
    (("--suspend",), "suspend_vm", "suspended"),
], ids=["save", "suspend"])
def test_down_reports_each_running_vm_it_brings_down(cli, monkeypatch, args, method, line):
    run, quiet = cli
    monkeypatch.setattr(BoxmanManager, "_get_vm_states", lambda self: {VM: "running"})
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(LibVirtSession, method, lambda *a: True)
    out = run("down", *args)
    _visible(out, quiet, f"VM '{VM}' {line}", "infrastructure is down")


def test_down_says_a_paused_vm_comes_back_running(cli, monkeypatch):
    """A paused VM is saved, and the next up brings it back running, not
    paused: the one line of down that says what the user would not guess."""
    run, quiet = cli
    monkeypatch.setattr(BoxmanManager, "_get_vm_states", lambda self: {VM: "paused"})
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(LibVirtSession, "save_vm", lambda *a: True)
    out = run("down")
    _visible(out, quiet,
             f"VM '{VM}' is paused; saving it, and the next 'up' brings it back running",
             f"VM '{VM}' state saved", "infrastructure is down")


def _run_parallel_collecting(self, tasks, **kwargs):
    results, failures = {}, {}
    for name, target, args in tasks:
        try:
            results[name] = target(*args)
        except Exception as exc:  # what the real runner does
            failures[name] = exc
    return results, failures


def test_down_announces_nothing_for_a_vm_it_could_not_save(cli, monkeypatch):
    run, _quiet = cli
    monkeypatch.setattr(BoxmanManager, "_get_vm_states", lambda self: {VM: "running"})
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel_collecting)
    monkeypatch.setattr(LibVirtSession, "save_vm", lambda *a: False)
    out = run("down", expected_exit=2)
    assert "state saved" not in out
    assert "infrastructure is down" not in out
    assert f"could not bring down 1 VM(s) ({VM})" in out


@pytest.mark.parametrize("empty", [False, True], ids=["rows", "empty"])
def test_storage_df_prints_its_report(cli, tmp_path, monkeypatch, empty):
    run, quiet = cli
    if not empty:
        (tmp_path / f"{VM}.qcow2").write_bytes(b"disk")
    monkeypatch.setattr(StorageManager, "count_snapshots", lambda *a, **k: 1)
    monkeypatch.setattr(StorageManager, "snapshot_memory_files", lambda *a: [])
    monkeypatch.setattr(LibVirtSession, "snapshot_memory_images", lambda *a: {})
    monkeypatch.setattr(StorageManager, "disk_info", lambda *a: {
        "actual-size": 1024, "virtual-size": 2048})
    monkeypatch.setattr(StorageManager, "disk_chain", lambda *a: ["disk"])
    monkeypatch.setattr(StorageManager, "disk_measure", lambda *a: {"required": 512})
    out = run("storage", "df")
    _visible(out, quiet, "SNAPMEM", "RECLAIM~",
             "(no qcow2 disks found on host)" if empty else f"{VM}.qcow2")


def test_storage_trim_dry_run_prints_what_it_would_do(cli, monkeypatch):
    run, quiet = cli
    monkeypatch.setattr(StorageManager, "is_running", lambda *a: True)
    monkeypatch.setattr(StorageManager, "has_discard_unmap", lambda *a: True)
    monkeypatch.setattr(StorageManager, "fstrim_guest", lambda *a: pytest.fail("trimmed"))
    out = run("storage", "trim", "--dry-run")
    _visible(out, quiet, f"[dry-run] would fstrim: {VM}")


def test_storage_compact_dry_run_prints_what_it_would_do(cli, tmp_path, monkeypatch):
    run, quiet = cli
    (tmp_path / f"{VM}.qcow2").write_bytes(b"disk")
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(StorageManager, "is_running", lambda *a: True)
    monkeypatch.setattr(StorageManager, "count_snapshots", lambda *a, **k: 0)
    monkeypatch.setattr(StorageManager, "disk_info", lambda *a: {"actual-size": 1024})
    monkeypatch.setattr(StorageManager, "disk_measure", lambda *a: {"required": 512})
    for verb in ("shutdown_and_wait", "compact_disk", "start"):
        monkeypatch.setattr(StorageManager, verb, lambda *a, _v=verb, **k: pytest.fail(_v))
    out = run("storage", "compact", "--dry-run")
    _visible(out, quiet, f"[dry-run] would shutdown {VM}",
             f"[dry-run] {VM}: would compact {VM}.qcow2 method=auto allocated=1024 "
             "estimated_after=512")


@pytest.mark.parametrize("empty", [False, True], ids=["rows", "empty"])
def test_snapshot_list_prints_vm_and_snapshots(cli, monkeypatch, empty):
    run, quiet = cli
    monkeypatch.setattr(SnapshotManager, "list_snapshots", lambda *a, **k: [] if empty else [
        {"name": "s1", "description": "before update", "disk_only": True}])
    out = run("snapshot", "list")
    _visible(out, quiet, "vm: node01 (cluster c1)",
             "(no snapshots)" if empty else "Snapshot: s1 - Description: before update (disk only)")


def test_snapshot_list_names_each_vm_as_the_conf_does(cli, request, monkeypatch):
    """A VM's block opens with its name in conf.yml and its cluster, as a
    docker-compose cluster's does; the libvirt domain's name is for -v."""
    run, quiet = cli
    verbose = bool(set(request.node.callspec.params["cli"]) & {"-v", "-vv"})
    monkeypatch.setattr(SnapshotManager, "list_snapshots", lambda *a, **k: [])
    out = run("snapshot", "list")
    _visible(out, quiet, "vm: node01 (cluster c1)\n", "  (no snapshots)\n")
    if not quiet:
        assert out.index("vm: node01 (cluster c1)") < out.index("(no snapshots)")
    assert out.count(f"list the snapshots for the vm: {VM}") == (1 if verbose else 0)


def test_both_snapshot_reports_say_none_alike(cli, fake_shell):
    """One wording for a list read with nothing in it: ``(no snapshots)``,
    where the report's rows would be, in snapshot list (under each VM) and
    in snapshot log (printed, as its rows are, so -q keeps it)."""
    run, quiet = cli
    fake_shell.on("virsh", "snapshot-list")
    fake_shell.on("virsh", "snapshot-current", code=1,
                  stderr="error: domain has no current snapshot\n")
    _visible(run("snapshot", "list"), quiet, "vm: node01 (cluster c1)\n", "  (no snapshots)\n")
    assert run("snapshot", "log") == "(no snapshots)\n"


def test_snapshot_list_never_reports_an_unread_list_as_empty(cli, monkeypatch):
    run, _quiet = cli

    def failed(self, vm_name, why=None):
        why.append("error: failed to get domain")
        return None

    monkeypatch.setattr(SnapshotManager, "_read_snapshot_graph", failed)
    out = run("snapshot", "list", expected_exit=2)
    assert "(no snapshots)" not in out
    assert out.count(f"could not list the snapshots of vm {VM}: "
                     "error: failed to get domain") == 1
    assert f"could not list the snapshots of {VM} (see the errors above)" in out


DUMP = ("<domainsnapshot><name>{0}</name><state>running</state>"
        "<description>{0} kept</description></domainsnapshot>")


@pytest.mark.parametrize("readable", [True, False], ids=["some-read", "none-read"])
@pytest.mark.parametrize("stderr,cause", [
    ("error: Permission denied on s1\n", "error: Permission denied on s1"),
    ("", "virsh snapshot-dumpxml failed"),
], ids=["virsh-says-why", "virsh-says-nothing"])
def test_snapshot_list_names_a_snapshot_it_could_not_read(cli, fake_shell, readable,
                                                          stderr, cause):
    run, quiet = cli
    fake_shell.on("virsh", "snapshot-list", stdout="s1\ns2\n" if readable else "s1\n")
    fake_shell.on("virsh", "snapshot-dumpxml", code=1, stderr=stderr,
                  when=lambda call: call.argv[-1] == "s1")
    fake_shell.on("virsh", "snapshot-dumpxml", stdout=DUMP.format("s2"),
                  when=lambda call: call.argv[-1] == "s2")
    out = run("snapshot", "list", expected_exit=2)
    assert out.count(f"could not read snapshot s1 of vm {VM}: {cause}; "
                     "left out of the list") == 1
    assert "(no snapshots)" not in out
    assert "Snapshot: s1 " not in out
    if readable and not quiet:
        assert out.count("Snapshot: s2 - Description: s2 kept") == 1


def test_a_list_virsh_refused_is_an_error_not_an_empty_one(cli, fake_shell):
    run, _quiet = cli
    fake_shell.on("virsh", "snapshot-list", code=1,
                  stderr=f"error: failed to get domain '{VM}'\n")
    out = run("snapshot", "list", expected_exit=2)
    assert "(no snapshots)" not in out
    assert out.count(f"could not list the snapshots of vm {VM}: "
                     f"error: failed to get domain '{VM}'") == 1


def test_a_list_virsh_could_not_run_is_an_error_not_an_empty_one(cli, fake_shell):
    run, _quiet = cli
    fake_shell.on("virsh", "snapshot-list", raises=OSError("virsh: not found"))
    out = run("snapshot", "list", expected_exit=2)
    assert "(no snapshots)" not in out
    assert out.count(f"error listing snapshots for vm {VM}: virsh: not found") == 1


def test_a_failed_list_that_says_nothing_still_names_the_command(cli, fake_shell):
    run, _quiet = cli
    fake_shell.on("virsh", "snapshot-list", code=1)
    out = run("snapshot", "list", expected_exit=2)
    assert out.count(
        f"could not list the snapshots of vm {VM}: virsh snapshot-list failed") == 1


OTHER = VM.replace("node01", "node02")
MIXED_PROJECT = (
    "version: '2.0'\nproject: demo\nprovider:\n  libvirt:\n    use_sudo: false\n"
    "clusters:\n  c1:\n    workdir: {workdir}\n    vms:\n      node01: {{}}\n"
    "      node02: {{}}\n  web:\n    provider: docker-compose\n"
    "    workdir: {workdir}/web\n    boxes:\n      app:\n        image: debian:12\n")


def test_every_vm_and_cluster_is_listed_before_it_fails(cli, tmp_path, fake_shell):
    """node01's list fails: node02 and the docker-compose cluster after it
    are still listed, and only then does the command fail."""
    run, quiet = cli
    (tmp_path / "conf.yml").write_text(MIXED_PROJECT.format(workdir=tmp_path))
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "snapshots.json").write_text(
        '{"c1": {"created": "2026-01-01", "description": "web kept"}}')
    fake_shell.on("virsh", "snapshot-list", code=1, stderr="error: boom\n",
                  when=lambda call: VM in call.argv)
    fake_shell.on("virsh", "snapshot-list", stdout="s1\n",
                  when=lambda call: OTHER in call.argv)
    fake_shell.on("virsh", "snapshot-dumpxml", stdout=DUMP.format("s1"))
    out = run("snapshot", "list", expected_exit=2)
    end = out.index(f"could not list the snapshots of {VM} (see the errors above)")
    assert -1 < out.find(f"could not list the snapshots of vm {VM}: error: boom") < end
    if not quiet:
        assert -1 < out.find("Snapshot: s1 - Description: s1 kept") < end
        assert -1 < out.find("cluster: web (docker-compose)") < end
        assert -1 < out.find("c1  created=2026-01-01  web kept") < end


def _node01_unread(tmp_path, fake_shell, stderr="error: boom\n", conf=MIXED_PROJECT):
    """*conf*, node01's list refused with *stderr*, node02's s1 read."""
    (tmp_path / "conf.yml").write_text(conf.format(workdir=tmp_path))
    fake_shell.on("virsh", "snapshot-list", code=1, stderr=stderr,
                  when=lambda call: VM in call.argv)
    fake_shell.on("virsh", "snapshot-list", stdout="s1\n",
                  when=lambda call: OTHER in call.argv)
    fake_shell.on("virsh", "snapshot-dumpxml", stdout=DUMP.format("s1"))
    fake_shell.on("virsh", "snapshot-current", stdout="s1\n")


LOG_ROW = '* s1  ?  "s1 kept"  [c1_node02]  ← current\n'


def test_snapshot_log_prints_what_it_read_then_fails(cli, tmp_path, fake_shell):
    """node01's list fails: node02's row is printed all the same, and the
    command ends in one line naming node01 and what virsh said, exit 2.
    Printed, and logged at error: -q keeps both."""
    run, _quiet = cli
    _node01_unread(tmp_path, fake_shell)
    out = run("snapshot", "log", expected_exit=2)
    assert out == LOG_ROW + f"could not list the snapshots of vm {VM}: error: boom\n"


def test_snapshot_log_json_is_what_it_read_its_error_on_stderr(cli, tmp_path, fake_shell):
    run, _quiet = cli
    _node01_unread(tmp_path, fake_shell)
    out, err = run("snapshot", "log", "--json", expected_exit=2, stderr=True)
    assert [(row["name"], row["vms"], row["current_for"]) for row in json.loads(out)] == [
        ("s1", ["c1_node02"], ["c1_node02"])]
    assert err == f"could not list the snapshots of vm {VM}: error: boom\n"


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_snapshot_log_that_read_nothing_says_no_snapshots_nowhere(cli, fake_shell, as_json):
    """No list read: the text says nothing in place of the rows, as it read
    no list to find nothing in; the JSON is the rows read, none."""
    run, _quiet = cli
    fake_shell.on("virsh", "snapshot-list", code=1,
                  stderr=f"error: failed to get domain '{VM}'\n")
    out, err = run("snapshot", "log", *(["--json"] if as_json else []),
                   expected_exit=2, stderr=True)
    error = f"could not list the snapshots of vm {VM}: error: failed to get domain '{VM}'\n"
    assert (out, err) == (("[]\n", error) if as_json else (error, ""))


def test_snapshot_log_names_each_vm_it_could_not_read_in_one_line(cli, tmp_path, fake_shell):
    """virsh's reason in two lines, and none at all: one line still."""
    run, _quiet = cli
    _node01_unread(tmp_path, fake_shell, stderr=(
        "error: failed to connect to the hypervisor\n"
        "error: Failed to connect socket to '/run/libvirt/virtqemud-sock'\n"))
    fake_shell.on("virsh", "snapshot-list", code=1, when=lambda call: OTHER in call.argv)
    out = run("snapshot", "log", expected_exit=2)
    assert out == (
        f"could not list the snapshots of vm {VM}: error: failed to connect to the "
        "hypervisor error: Failed to connect socket to '/run/libvirt/virtqemud-sock'; "
        f"could not list the snapshots of vm {OTHER}: virsh snapshot-list failed\n")


TWO_VMS = (
    "project: demo\nprovider:\n  libvirt:\n    use_sudo: false\n"
    "clusters:\n  c1:\n    workdir: {workdir}\n    vms:\n      node01: {{}}\n"
    "      node02: {{}}\n")


def test_storage_df_shows_a_count_it_could_not_read_as_unknown(cli, tmp_path, fake_shell):
    """node01's list fails: its SNAPS is ``?``, not 0, node02's is counted,
    and once the table is printed the command ends in one line naming
    node01 and what virsh said, exit 2."""
    run, quiet = cli
    _node01_unread(tmp_path, fake_shell, conf=TWO_VMS)
    for vm in (VM, OTHER):
        (tmp_path / f"{vm}.qcow2").write_bytes(b"disk")
    fake_shell.on("qemu-img", "info", stdout='{"actual-size": 1024, "virtual-size": 2048}')
    fake_shell.on("qemu-img", "info", "--backing-chain", stdout='[{"filename": "disk"}]')
    fake_shell.on("qemu-img", "measure", stdout='{"required": 512}')
    lines = run("storage", "df", expected_exit=2).splitlines()
    rows = {cells[0]: cells[5] for cells in map(str.split, lines)
            if len(cells) == 8 and cells[1] == f"{cells[0]}.qcow2"}
    assert rows == ({} if quiet else {VM: "?", OTHER: "1"})
    assert lines[-1] == f"could not list the snapshots of vm {VM}: error: boom"


def test_storage_df_of_a_vm_with_no_disk_shows_no_count_to_fail(cli, fake_shell):
    """Not made yet: no disk, no domain. The table has no row to show its
    count in, so the list virsh cannot give is no error."""
    run, quiet = cli
    fake_shell.on("virsh", "snapshot-list", code=1,
                  stderr=f"error: failed to get domain '{VM}'\n")
    out = run("storage", "df")
    assert "could not list the snapshots" not in out
    if not quiet:
        assert out.count("(no qcow2 disks found on host)") == 1


def _compact_host(tmp_path, fake_shell):
    """Two running VMs, each with a disk on the host, and node01's snapshot
    list refused. Each VM is compacted in a worker process of its own,
    whose commands the fake answers but cannot record: what changes a VM
    is noted, by whichever process runs it, in the file returned."""
    (tmp_path / "conf.yml").write_text(TWO_VMS.format(workdir=tmp_path))
    for vm in (VM, OTHER):
        (tmp_path / f"{vm}.qcow2").write_bytes(b"disk")
    ran = tmp_path / "ran"
    ran.write_text("")

    def note(call):
        with open(ran, "a") as fobj:
            fobj.write(" ".join(call.argv) + "\n")

    def domstate(call):
        down = f"shutdown {call.argv[-1]}" in ran.read_text()
        return "shut off\n" if down else "running\n"

    fake_shell.on("virsh", "domstate", does=domstate)
    fake_shell.on("virsh", "snapshot-list", code=1, stderr="error: boom\n",
                  when=lambda call: VM in call.argv)
    fake_shell.on("virsh", "snapshot-list", stdout="\n", when=lambda call: OTHER in call.argv)
    for words in (("virsh", "shutdown"), ("virsh", "start"), ("qemu-img", "convert")):
        fake_shell.on(*words, does=note)
    fake_shell.on("qemu-img", "info", stdout='{"actual-size": 1024}')
    fake_shell.on("qemu-img", "measure", stdout='{"required": 512}')
    return ran


@pytest.mark.parametrize("dry_run", [False, True], ids=["compact", "dry-run"])
def test_storage_compact_refuses_a_vm_whose_snapshots_it_could_not_count(
        cli, tmp_path, fake_shell, dry_run):
    """node01's list fails, which auto took for none and flattened its chain
    (convert), past the refusal to drop snapshots. Now nothing is run on it,
    not even the shutdown. node02 is shut down, compacted and started again
    all the same; then the command fails naming node01 and what virsh said,
    in one line, exit 2. A dry run, which tells what the compact would do,
    fails the same way."""
    run, _quiet = cli
    ran = _compact_host(tmp_path, fake_shell)
    out = run("storage", "compact", *(["--dry-run"] if dry_run else []), expected_exit=2)
    assert out.count(
        f"storage compact failed for {VM}: SnapshotError: could not list the snapshots "
        f"of vm {VM}: error: boom; whether a compact would drop one cannot be told, so "
        "its disks were left untouched\n") == 1
    assert out.endswith(f"storage compact failed for 1 VM(s) ({VM}); see the preceding "
                        "per-VM errors for the cause.\n")
    disk = tmp_path / f"{OTHER}.qcow2"
    assert sorted(ran.read_text().splitlines()) == ([] if dry_run else sorted([
        f"virsh -c qemu:///system shutdown {OTHER}",
        f"qemu-img convert -O qcow2 {disk} {disk}.compact-tmp",
        f"virsh -c qemu:///system start {OTHER}"]))


@pytest.mark.parametrize("empty", [False, True], ids=["rows", "empty"])
def test_compose_snapshot_list_prints_its_report(cli, monkeypatch, empty):
    run, quiet = cli
    session = MagicMock()
    session.snapshot_list_cluster.return_value = {} if empty else {
        "s1": {"created": "2026-01-01", "description": "before update",
               "boxes": {"web": "example:s1"}}}
    monkeypatch.setattr(BoxmanManager, "_select_vm_targets", lambda *a: [])
    monkeypatch.setattr(BoxmanManager, "_select_dc_clusters", lambda *a: [("web", {})])
    monkeypatch.setattr(BoxmanManager, "session_for_cluster", lambda *a: session)
    out = run("snapshot", "list")
    _visible(out, quiet, "cluster: web (docker-compose)",
             "(no snapshots)" if empty else "s1  created=2026-01-01  before update")
    if not empty and not quiet:
        assert out.count("web: example:s1") == 1


COMPOSE_PROJECT = (
    "version: '2.0'\nproject: demo\nclusters:\n  web:\n"
    "    provider: docker-compose\n    workdir: {workdir}\n"
    "    boxes:\n      app:\n        image: debian:12\n")


@pytest.mark.parametrize("record,mode,cause", [
    ('{"s1": {"created": "2026', 0o644, "Unterminated string"),
    ("[]", 0o644, "it holds a list, not a mapping of snapshots"),
    pytest.param("{}", 0o000, "Permission denied", marks=pytest.mark.skipif(
        os.geteuid() == 0, reason="root reads a file of mode 0000")),
], ids=["truncated", "a-list", "unreadable"])
def test_a_compose_record_that_cannot_be_read_is_an_error(cli, tmp_path, record, mode, cause):
    """The real docker-compose session reads the cluster's record: one it
    cannot read is not a cluster with no snapshots."""
    run, quiet = cli
    workdir = tmp_path / "web"
    workdir.mkdir()
    record_path = workdir / "snapshots.json"
    record_path.write_text(record)
    record_path.chmod(mode)
    (tmp_path / "conf.yml").write_text(COMPOSE_PROJECT.format(workdir=workdir))
    out = run("snapshot", "list", expected_exit=2)
    assert "(no snapshots)" not in out
    assert out.count(f"[web] could not read {record_path}: ") == 1
    assert cause in out
    assert "could not list the snapshots of web (see the errors above)" in out
    if not quiet:
        assert out.count("cluster: web (docker-compose)") == 1


def _compose_record(tmp_path, fake_shell, record):
    """COMPOSE_PROJECT, its record holding *record*, and its one container
    up: the record's path."""
    workdir = tmp_path / "web"
    workdir.mkdir()
    record_path = workdir / "snapshots.json"
    record_path.write_text(record)
    (tmp_path / "conf.yml").write_text(COMPOSE_PROJECT.format(workdir=workdir))
    fake_shell.on("env", "docker", "compose", "ps",
                  stdout='{"Service":"app","Name":"demo-app-1"}')
    return record_path


@pytest.mark.parametrize("record,mode,cause", [
    ('{"s1": {"created": "2026', 0o644, "Unterminated string"),
    ("[]", 0o644, "it holds a list, not a mapping of snapshots"),
    pytest.param("{}", 0o000, "Permission denied", marks=pytest.mark.skipif(
        os.geteuid() == 0, reason="root reads a file of mode 0000")),
], ids=["truncated", "a-list", "unreadable"])
def test_a_compose_take_refuses_a_record_it_cannot_read(cli, tmp_path, fake_shell,
                                                        record, mode, cause):
    """Taken for a record of no snapshots, it let the take commit -- had the
    name been one it holds, over that snapshot's tag -- and then write it
    again with the new snapshot alone. Now nothing is run, and the record is
    left as it is: the take fails naming the file and the cause."""
    run, _quiet = cli
    record_path = _compose_record(tmp_path, fake_shell, record)
    record_path.chmod(mode)
    fake_shell.on("docker", "commit")
    out = run("snapshot", "take", "--name", "s2", expected_exit=2)
    record_path.chmod(0o644)
    assert record_path.read_text() == record
    assert fake_shell.calls == []
    assert out.count(f"[web] could not read {record_path}: ") == 1
    assert cause in out
    assert out.count(
        "[web] snapshot take failed: [web] refusing to take snapshot 's2': the record of "
        "the cluster's snapshots cannot be read (the error above says why), and a take "
        "writes it again; nothing was committed\n") == 1
    assert out.endswith("snapshot take failed for docker-compose cluster(s): web\n")


def test_a_compose_take_does_not_write_a_record_it_can_no_longer_read(cli, tmp_path,
                                                                     fake_shell):
    """Read as the take began, the record is broken by the time it is to be
    written again, with the new snapshot in it: the take is undone, and the
    record is left as it is."""
    run, _quiet = cli
    record_path = _compose_record(tmp_path, fake_shell, (
        '{"s1": {"boxes": {"app": "boxman/demo_web_app:s1"}, "created": "2026"}}'))

    def breaks_the_record(_call):
        record_path.write_text('{"s1": {"boxes"')

    fake_shell.on("docker", "commit", does=breaks_the_record)
    fake_shell.on("docker", "image", "rm")
    out = run("snapshot", "take", "--name", "s2", expected_exit=2)
    assert record_path.read_text() == '{"s1": {"boxes"'
    committed = [call.argv[-1] for call in fake_shell.calls if call.argv[1] == "commit"]
    removed = [call.argv[-1] for call in fake_shell.calls if call.argv[1:3] == ["image", "rm"]]
    assert len(committed) == 1 and removed == committed
    assert out.count(
        "[web] snapshot take failed: [web] snapshot 's2' not taken: the record of the "
        "cluster's snapshots cannot be read now (the error above says why), and written "
        "again it would hold this one alone; its images were removed again\n") == 1


@pytest.mark.parametrize("noop", [False, True], ids=["plan", "nothing-to-collapse"])
def test_collapse_dry_run_prints_plan_without_mutating(cli, tmp_path, monkeypatch, noop):
    run, quiet = cli
    snapshot_files = tmp_path / "snapshot-files"
    snapshot_files.mkdir()
    vm = _RevertingLibvirt(snapshot_files)
    vm.take("s1")
    if not noop:
        vm.take("s2")
    sm = SnapshotManager({"use_sudo": False})
    execute, shell = _restoring(sm, vm)
    monkeypatch.setattr("boxman.providers.libvirt.snapshot.SnapshotManager", lambda *a: sm)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(BoxmanManager, "_select_vm_targets", lambda *a: [
        (vm.VM, "c1", "node01", str(vm.workdir))])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with execute, shell:
        out = run("snapshot", "collapse", "--to", "s1", "--dry-run")
    if noop:
        _visible(out, quiet, "nothing to collapse")
    else:
        _visible(out, quiet, "would drop 1 snapshot(s)", "would rebase", "would keep ['s1']",
                 "would record", "it is the disk vda runs on", "would remove")
    assert all(p.read_bytes() == data for p, data in before.items())
    assert set(vm.snapshots) == ({"s1"} if noop else {"s1", "s2"})


def test_collapse_reports_nothing_to_collapse_without_dry_run(cli, tmp_path, monkeypatch):
    run, quiet = cli
    snapshot_files = tmp_path / "snapshot-files"
    snapshot_files.mkdir()
    vm = _RevertingLibvirt(snapshot_files, state="shut off")
    vm.take("s1")
    sm = SnapshotManager({"use_sudo": False})
    execute, shell = _restoring(sm, vm)
    monkeypatch.setattr("boxman.providers.libvirt.snapshot.SnapshotManager", lambda *a: sm)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(BoxmanManager, "_select_vm_targets", lambda *a: [
        (vm.VM, "c1", "node01", str(vm.workdir))])
    with execute, shell:
        out = run("snapshot", "collapse", "--to", "s1", "-y")
    _visible(out, quiet, f"collapse: nothing is built on 's1' on {vm.VM}; nothing to collapse")
    assert set(vm.snapshots) == {"s1"}


def _collapsing(tmp_path, monkeypatch, *snapshots, libvirt=_RevertingLibvirt):
    """A shut-off VM with *snapshots* taken in turn, the collapse routed
    through it: the VM and the patches to run it under."""
    snapshot_files = tmp_path / "snapshot-files"
    snapshot_files.mkdir()
    vm = libvirt(snapshot_files, state="shut off")
    for name in snapshots:
        vm.take(name)
    sm = SnapshotManager({"use_sudo": False})
    monkeypatch.setattr("boxman.providers.libvirt.snapshot.SnapshotManager", lambda *a: sm)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    monkeypatch.setattr(BoxmanManager, "_select_vm_targets", lambda *a: [
        (vm.VM, "c1", "node01", str(vm.workdir))])
    return vm, _restoring(sm, vm)


def test_collapse_reports_what_it_did(cli, tmp_path, monkeypatch):
    run, quiet = cli
    vm, (execute, shell) = _collapsing(tmp_path, monkeypatch, "s1", "s2")
    monkeypatch.setattr(LibVirtSession, "memory_images_recorded", vm.recorded)
    monkeypatch.setattr(StorageManager, "is_running", lambda *a: False)
    with execute, shell:
        out = run("snapshot", "collapse", "--to", "s1", "-y")
    _visible(out, quiet, f"collapse ok: {vm.VM} — runs on 's1' now; every other snapshot kept")
    assert set(vm.snapshots) == {"s1"}


@pytest.mark.parametrize("dry_run", [False, True], ids=["collapse", "dry-run"])
def test_a_collapse_names_the_list_virsh_could_not_give(cli, monkeypatch, fake_shell,
                                                        dry_run):
    """Not "snapshot 's1' not in chain", as for a list with nothing in it:
    the VM and what virsh said, then the refusal, exit 2; nothing else is
    run."""
    run, _quiet = cli
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    fake_shell.on("virsh", "snapshot-info")
    fake_shell.on("virsh", "snapshot-list", code=1, stderr="error: boom\n")
    out = run("snapshot", "collapse", "--to", "s1", "--dry-run" if dry_run else "-y",
              expected_exit=2)
    assert out.count(f"could not list the snapshots of vm {VM}: error: boom; nothing "
                     "shows what is built on them\n") == 1
    assert "not in chain" not in out
    assert [" ".join(call.argv[-3:]) for call in fake_shell.calls] == (
        [f"snapshot-info {VM} s1"] if dry_run else []) + [f"snapshot-list {VM} --name"]


class _ListLostAfterTheDrop(_RevertingLibvirt):
    """libvirt that cannot be reached for a snapshot list once a collapse
    has dropped a snapshot, and refuses every redefine, so the target still
    records the overlay the collapse merged into the head."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.fail_redefine = "error: failed to connect to the hypervisor"

    def __call__(self, *args, **kw):
        if args[0] == "snapshot-list" and any(c[0] == "snapshot-delete" for c in self.calls):
            self.calls.append(args)
            return _result(ok=False, stderr="error: failed to connect to the hypervisor\n"
                                            "error: no socket\n")
        return super().__call__(*args, **kw)


def test_a_collapse_removes_nothing_it_cannot_check_after_a_lost_list(
        cli, tmp_path, monkeypatch):
    """After the rebase, the cleanup asks the snapshots left what they still
    record. A list virsh could not give was taken for none of them: only the
    heads were kept, and s1's overlay, which its record still names, was
    removed. Now it is kept, and named; the collapse itself is done."""
    run, quiet = cli
    vm, (execute, shell) = _collapsing(tmp_path, monkeypatch, "s1", "s2",
                                       libvirt=_ListLostAfterTheDrop)
    monkeypatch.setattr(LibVirtSession, "memory_images_recorded", vm.recorded)
    monkeypatch.setattr(StorageManager, "is_running", lambda *a: False)
    overlay, head = vm.snapshots["s1"]["disks"]["vda"], vm.live["vda"]
    with execute, shell:
        out = run("snapshot", "collapse", "--to", "s1", "-y")
    assert os.path.isfile(overlay)
    assert vm.snapshots["s1"]["disks"]["vda"] == overlay
    assert out.count(f"could not list the snapshots of vm {vm.VM}: error: failed to "
                     "connect to the hypervisor error: no socket; nothing shows what is "
                     "built on them\n") == 1
    assert out.count(f"not removing {overlay}, merged into {head}: ") == 1
    assert out.count(f"collapse ok: {vm.VM} — runs on 's1' now; every other snapshot "
                     "kept") == (0 if quiet else 1)


@pytest.mark.parametrize("answer,said", [
    ("n\n", "Aborted."), ("", "No input available, aborted.")], ids=["no", "no-input"])
def test_a_collapse_not_confirmed_says_so(cli, tmp_path, monkeypatch, answer, said):
    """As every other prompt of boxman: printed, so -q keeps it too."""
    run, _quiet = cli
    vm, (execute, shell) = _collapsing(tmp_path, monkeypatch, "s1", "s2")
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    with execute, shell:
        out = run("snapshot", "collapse", "--to", "s1")
    assert out.count(said) == 1
    assert set(vm.snapshots) == {"s1", "s2"}


def test_down_says_so_when_there_is_nothing_to_bring_down(cli, tmp_path):
    run, quiet = cli
    (tmp_path / "conf.yml").write_text(
        "project: demo\nprovider:\n  libvirt:\n    use_sudo: false\n"
        f"clusters:\n  c1:\n    workdir: {tmp_path}\n    vms: {{}}\n")
    out = run("down")
    _visible(out, quiet, "no VMs found in configuration")


def test_collapse_errors_remain_visible_even_when_quiet(cli, monkeypatch):
    run, _quiet = cli
    sm = SnapshotManager({"use_sudo": False})
    monkeypatch.setattr(sm.virsh, "execute", lambda *a, **kw: MagicMock(
        ok=False, stderr="snapshot does not exist"))
    monkeypatch.setattr("boxman.providers.libvirt.snapshot.SnapshotManager", lambda *a: sm)
    monkeypatch.setattr(BoxmanManager, "_run_parallel", _run_parallel)
    out = run("snapshot", "collapse", "--to", "missing", "--dry-run", expected_exit=2)
    assert "target snapshot 'missing' not found" in out
    assert "collapse dry-run failed" in out
