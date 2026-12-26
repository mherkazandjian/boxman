"""
Regression tests for #85 item 4: parallel child-process failures must be
reported, not swallowed — a worker that raises or is killed must surface as
a failure (and must never deadlock the parent on a blocking queue.get).
"""

import os
import time
import types
from unittest.mock import MagicMock, patch

import pytest

from boxman.exceptions import ProvisionError
from boxman.manager import BoxmanManager
from fakes.sessions import session_double

pytestmark = pytest.mark.unit


def _manager():
    mgr = BoxmanManager.__new__(BoxmanManager)
    mgr.config = {
        "project": "demo",
        "clusters": {
            "cluster_1": {
                "workdir": "/tmp/ws/c1",
                # what its VMs are cloned from, which update's checks ask for
                "base_image": "tpl",
                "vms": {"node01": {}},
            },
        },
    }
    mgr.provider = session_double()
    # No managed saved state by default: these helpers build managers for
    # tests about other things, and a MagicMock would otherwise answer the
    # managed-save/snapshot conflict probe with a truthy mock (#164 FB-3).
    mgr.provider.has_managed_save.return_value = False
    mgr.logger = MagicMock()
    return mgr


def _ok_worker(value):
    return value


def _raising_worker():
    raise RuntimeError("boom")


def _sleeping_worker(seconds):
    import time
    # In slices, as a worker waits on a command. A SIGTERM that is handled
    # just before time.sleep() enters its system call does not interrupt it,
    # so one long sleep can outlive the deadline of stop_workers(): with a
    # single sleep(30), the interrupt test took 17 s in 6 of 391 runs (about
    # 1.5 in 100).
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        time.sleep(0.01)
    return "late"


def _dying_worker():
    # Killed before it can report — simulates a hard crash (OOM, segfault).
    os._exit(1)


def _dying_update_worker(*_args):
    # Same hard crash, but tolerant of the update-worker's arg list.
    os._exit(1)


def _command_worker(up, after):
    """Run, in one command, a program that takes a second over a SIGINT and
    a next step after it (see tests/test_utils_shell.py)."""
    from tests.test_utils_shell import _TRAPS_SIGINT, _program

    from boxman.utils import shell
    shell.run(f"{_program(_TRAPS_SIGINT, up)} && touch {after}", hide=True)
    return "ran"


class TestRunParallel:

    def test_success_collects_results(self):
        mgr = _manager()
        results, failures = mgr._run_parallel(
            [("a", _ok_worker, (1,)), ("b", _ok_worker, (2,))])
        assert results == {"a": 1, "b": 2}
        assert failures == {}

    def test_raising_worker_is_a_reported_failure(self):
        mgr = _manager()
        results, failures = mgr._run_parallel(
            [("good", _ok_worker, (1,)), ("bad", _raising_worker, ())])
        assert results == {"good": 1}
        assert "bad" in failures
        assert "boom" in failures["bad"]
        mgr.logger.error.assert_called()

    def test_killed_worker_is_a_failure_not_a_hang(self):
        mgr = _manager()
        results, failures = mgr._run_parallel([("dead", _dying_worker, ())])
        assert results == {}
        assert "dead" in failures

    def test_empty_task_list(self):
        mgr = _manager()
        assert mgr._run_parallel([]) == ({}, {})


class TestOnResult:
    """``on_result`` hands each success to the caller as it is drained, so an
    interruption cannot discard work that has already come back (from Codex's
    review of #204)."""

    def test_called_for_each_success_and_not_for_failures(self):
        got = []
        _results, failures = _manager()._run_parallel(
            [("a", _ok_worker, (1,)), ("b", _raising_worker, ())],
            on_result=lambda label, payload: got.append((label, payload)))
        assert got == [("a", 1)]
        assert set(failures) == {"b"}

    def test_a_result_drained_before_an_interrupt_is_not_lost(self):
        import multiprocessing.connection as mpc
        real_wait = mpc.wait
        got = []

        def wait(objects, timeout=None):
            if got:  # the fast worker's result is already in hand
                raise KeyboardInterrupt
            return real_wait(objects, timeout)

        with patch.object(mpc, "wait", side_effect=wait):
            with pytest.raises(KeyboardInterrupt):
                _manager()._run_parallel(
                    [("fast", _ok_worker, ("record",)),
                     ("slow", _sleeping_worker, (1.5,))],
                    max_workers=2,
                    on_result=lambda label, payload: got.append((label, payload)))
        assert got == [("fast", "record")]

    def test_a_result_queued_but_not_yet_drained_is_not_lost(self):
        """From round 2 of the review: the interrupt lands after the fast
        worker exited -- its result already flushed to the queue -- but
        before the parent drained it."""
        import multiprocessing.connection as mpc
        real_wait = mpc.wait
        got = []
        interrupted = []

        # multiprocessing polls its queue and joins through this same
        # function, so interrupt once, as a real Ctrl-C does
        def wait(objects, timeout=None):
            ready = real_wait(objects, timeout)
            if ready and not interrupted:  # a worker exited, undrained
                interrupted.append(True)
                raise KeyboardInterrupt
            return ready

        with patch.object(mpc, "wait", side_effect=wait):
            with pytest.raises(KeyboardInterrupt):
                _manager()._run_parallel(
                    [("fast", _ok_worker, ("record",)),
                     ("slow", _sleeping_worker, (30,))],
                    max_workers=2,
                    on_result=lambda label, payload: got.append((label, payload)))
        assert got == [("fast", "record")]

    def test_an_interrupt_stops_the_workers_still_running(self):
        import multiprocessing
        import multiprocessing.connection as mpc
        real_wait = mpc.wait
        interrupted = []

        def wait(objects, timeout=None):
            if not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt
            return real_wait(objects, timeout)

        started = time.monotonic()
        with patch.object(mpc, "wait", side_effect=wait):
            with pytest.raises(KeyboardInterrupt):
                _manager()._run_parallel(
                    [("slow", _sleeping_worker, (30,)),
                     ("slower", _sleeping_worker, (30,))],
                    max_workers=2)
        assert multiprocessing.active_children() == []
        assert time.monotonic() - started < 15

    def test_a_failing_callback_stops_the_batch_and_is_not_called_again(self):
        import multiprocessing
        calls = []

        def boom(label, payload):
            calls.append(label)
            time.sleep(0.5)  # the other fast result is queued meanwhile
            raise RuntimeError("callback probe")

        with pytest.raises(RuntimeError, match="callback probe"):
            _manager()._run_parallel(
                [("fast", _ok_worker, (1,)),
                 ("also-fast", _ok_worker, (2,)),
                 ("slow", _sleeping_worker, (30,)),
                 ("pending", _ok_worker, (3,))],
                max_workers=3, on_result=boom)
        assert len(calls) == 1
        assert multiprocessing.active_children() == []



def _run_scenario(code: str, timeout: float = 30, stderr: bool = False):
    """Run *code* in a child python leading its own process group, so a
    real SIGINT can reach every process in it -- as a terminal's Ctrl-C
    does -- without interrupting pytest. A hang is a failure, not a stall.
    Return what it printed, and with *stderr*, its stderr too."""
    import signal
    import subprocess
    import sys

    from tests.test_utils_shell import _SIGINT_AS_PYTHON_SETS_IT
    proc = subprocess.Popen(
        [sys.executable, "-c", _SIGINT_AS_PYTHON_SETS_IT + code], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        pytest.fail(f"the interrupted batch hung\n{out}\n{err[-3000:]}")
    return (out, err) if stderr else out


class TestARealCtrlC:
    """From round 3 of the review: interrupts delivered as real signals,
    not raised from a patched function."""

    def test_a_group_ctrl_c_during_publication_does_not_hang(self):
        """A terminal Ctrl-C also reaches the workers. One interrupted while
        its result was half written left the rest of the message missing,
        and the parent's cleanup drain waited for it forever.

        Events place the interrupt, not sleeps: "big" publishes only once
        "fast" has been delivered, and the group is interrupted as soon as
        big's first bytes can be read, while a result far larger than a pipe
        holds is still being written. A fixed sleep assumed "fast" came
        back first, which a loaded machine does not guarantee (#231)."""
        out = _run_scenario("""
import multiprocessing, os, signal, time
import multiprocessing.connection as mpc
from unittest.mock import patch
from tests.test_parallel_failures import _gated_big_payload_worker, _manager, _ok_worker

real_wait = mpc.wait
gate = multiprocessing.Event()
got = []
fired = []

def wait(objects, timeout=None):
    ready = real_wait(objects, timeout)
    if got == ["fast"] and not fired:
        gate.set()  # "fast" is in hand, so "big" may publish
        # a poll of the result queue has data (a worker exiting would be
        # an int sentinel): big's result has started through the pipe
        if ready and not isinstance(ready[0], int):
            fired.append(True)
            os.killpg(os.getpgrp(), signal.SIGINT)
            time.sleep(5)  # the interrupt lands here
    return ready

with patch.object(mpc, "wait", side_effect=wait):
    try:
        _manager()._run_parallel(
            [("fast", _ok_worker, ("record",)),
             ("big", _gated_big_payload_worker, (gate, 1 << 20))],
            max_workers=2, on_result=lambda label, payload: got.append(label))
    except KeyboardInterrupt:
        print("interrupted")
print("fired", bool(fired))
print("got", ",".join(got))
print("active", len(multiprocessing.active_children()))
""")
        assert "fired True" in out
        assert "interrupted" in out
        assert "got fast,big" in out
        assert "active 0" in out

    def test_a_second_ctrl_c_during_cleanup_changes_nothing(self):
        """It escaped the cleanup, replaced the error that started it, and
        left the workers it had not yet stopped running."""
        out = _run_scenario("""
import multiprocessing, signal
import multiprocessing.process as mpp
from unittest.mock import patch
from tests.test_parallel_failures import _manager, _ok_worker, _sleeping_worker

real_terminate = mpp.BaseProcess.terminate
fired = []

def terminate(self):
    if not fired:
        fired.append(True)
        signal.raise_signal(signal.SIGINT)
    return real_terminate(self)

def boom(label, payload):
    raise RuntimeError("callback probe")

with patch.object(mpp.BaseProcess, "terminate", terminate):
    try:
        _manager()._run_parallel(
            [("fast", _ok_worker, (1,)), ("slow", _sleeping_worker, (30,))],
            max_workers=2, on_result=boom)
    except BaseException as exc:
        print("raised", type(exc).__name__, exc)
print("active", len(multiprocessing.active_children()))
print("sigint handler restored", signal.getsignal(signal.SIGINT) is signal.default_int_handler)
""")
        assert "raised RuntimeError callback probe" in out
        assert "active 0" in out
        assert "sigint handler restored True" in out

    @staticmethod
    def _interrupted_once_up(up, whole_group=False):
        """Scenario code that starts a thread to SIGINT the scenario's
        Python alone, or its whole process group, once *up* exists."""
        return f"""
import os, signal, threading, time

def interrupt():
    deadline = time.monotonic() + 20
    while not os.path.exists({str(up)!r}) and time.monotonic() < deadline:
        time.sleep(0.05)
    if {whole_group!r}:
        os.killpg(os.getpgrp(), signal.SIGINT)
    else:
        os.kill(os.getpid(), signal.SIGINT)

threading.Thread(target=interrupt, daemon=True).start()
"""

    @pytest.mark.parametrize("whole_group", [False, True],
                             ids=["to-the-parent-alone", "to-the-whole-group"])
    def test_a_ctrl_c_stops_the_command_a_worker_runs(self, whole_group, tmp_path):
        """A SIGINT to the parent alone reached no worker: the parent's
        SIGTERM ended the worker there and then, and the command it ran went
        on alone, past boxman's exit (#294). The SIGTERM is a Ctrl-C to the
        worker now, which stops its command first. A Ctrl-C at the terminal
        reaches the worker too, which is stopping its command when the
        parent's SIGTERM comes: taken for a second Ctrl-C, that would cut
        the command's handler short."""
        from tests.test_utils_shell import _running

        up, after = tmp_path / "up", tmp_path / "after"
        out = _run_scenario(self._interrupted_once_up(up, whole_group) + f"""
import multiprocessing
from tests.test_parallel_failures import _command_worker, _manager
try:
    _manager()._run_parallel([("vm01", _command_worker, ({str(up)!r}, {str(after)!r}))])
except KeyboardInterrupt:
    print("interrupted")
print("active", len(multiprocessing.active_children()))
""")
        assert "interrupted" in out
        assert "active 0" in out
        assert (tmp_path / "up.sigints").read_text().splitlines() == ["SIGINT"]
        assert (tmp_path / "up.sigint").exists()
        assert not _running(up)
        assert not after.exists()

    def test_a_ctrl_c_stops_the_commands_the_disk_workers_run(self, tmp_path):
        """``configure_vm_disks`` joins workers of its own: interrupted
        there, it left them configuring disks on their own once boxman had
        gone, and the interpreter's exit waited for them (#294). Stopped,
        they exit 130, without a traceback each (#294 review)."""
        from tests.test_utils_shell import _running

        up, after = tmp_path / "up", tmp_path / "after"
        out, err = _run_scenario(self._interrupted_once_up(up) + f"""
import multiprocessing
from unittest.mock import patch
from boxman.providers.libvirt.session import LibVirtSession
from tests.test_parallel_failures import _command_worker

def configure(self, disk_config, workdir, disk_prefix):
    return _command_worker({str(up)!r}, {str(after)!r}) == "ran"

session = LibVirtSession(config={{"provider": {{"libvirt": {{"use_sudo": False}}}}}})
with patch("boxman.providers.libvirt.session.DiskManager.configure_from_disk_config",
           configure):
    try:
        session.configure_vm_disks(vm_name="vm01", disks=[{{"name": "disk01"}}],
                                   workdir={str(tmp_path)!r}, disk_prefix="vm01")
    except KeyboardInterrupt:
        print("interrupted")
print("active", len(multiprocessing.active_children()))
""", stderr=True)
        assert "interrupted" in out
        assert "active 0" in out
        assert (tmp_path / "up.sigint").exists()
        assert not _running(up)
        assert not after.exists()
        assert "Traceback" not in err, err

    def test_a_stop_during_a_revert_releases_and_stamps_the_lock_and_ends_its_waiter(
            self, tmp_path):
        """#305 holds the revert lock of #303 across ``snapshot-revert``, in
        a try/finally: a stop of the revert's command, the worker stopped by
        its parent, must still release and stamp it, and a worker waiting
        for the same lock must not be left waiting."""
        import fcntl
        import time

        from tests.test_utils_shell import _TRAPS_SIGINT, _program, _running

        up, waiting = tmp_path / "up", tmp_path / "waiting"
        started = time.time()
        out = _run_scenario(f"""
import os
os.environ["HOME"] = {str(tmp_path)!r}
from boxman.providers.libvirt.revert_locks import RevertLock
from boxman.utils import shell

def hold():
    with RevertLock(["/isos/nixos"]) as lock:
        lock.reverting()
        # the snapshot-revert
        shell.run({_program(_TRAPS_SIGINT, up)!r}, hide=True)

def wait_for_it():
    with RevertLock(["/isos/nixos"],
                    on_wait=lambda key: open({str(waiting)!r}, "w").close()):
        open({str(tmp_path / 'got-it')!r}, "w").close()
""" + self._interrupted_once_up(waiting) + f"""
import multiprocessing, time
from tests.test_parallel_failures import _manager
def holder():
    hold()
def waiter():
    while not os.path.exists({str(up)!r}):
        time.sleep(0.05)
    wait_for_it()
try:
    _manager()._run_parallel([("vm01", holder, ()), ("vm02", waiter, ())])
except KeyboardInterrupt:
    print("interrupted")
print("active", len(multiprocessing.active_children()))
print("lock", RevertLock.path_for("/isos/nixos"))
""")
        assert "interrupted" in out and "active 0" in out, out
        assert (tmp_path / "up.sigint").exists()
        assert not _running(up)
        assert not (tmp_path / "got-it").exists()
        lock_file = out.split("lock ", 1)[1].split()[0]
        with open(lock_file, "rb+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert int(held.read().decode()) >= int(started) + 1

    def test_with_a_terminal_a_worker_its_parent_stops_has_its_command_sent_its_sigint(
            self, tmp_path):
        """``stop_workers()`` stops a worker, after another's failure, say:
        the worker's runner took that for a Ctrl-C at the terminal, which the
        command has had itself, and sent it nothing for STOP_TIMEOUT (#294
        review)."""
        from tests.test_utils_shell import _TRAPS_SIGINT, _interrupt, _program

        up = tmp_path / "up"
        out, err, code = _interrupt(tmp_path, f"""
import multiprocessing, os, time
from boxman.manager import _parallel_worker
from boxman.utils.shell import run, stop_workers
worker = multiprocessing.Process(target=_parallel_worker, args=(
    multiprocessing.Queue(), "vm01", run, ({_program(_TRAPS_SIGINT, up)!r},)))
worker.start()
deadline = time.monotonic() + 20
while not os.path.exists({str(up)!r}) and time.monotonic() < deadline:
    time.sleep(0.05)
started = time.monotonic()
stop_workers([worker])
print("stopped", round(time.monotonic() - started, 1), "exit", worker.exitcode, flush=True)
""", [], [], terminal=True)
        stopped = out.split()
        assert stopped[:1] == ["stopped"] and float(stopped[1]) < 5, (out, err)
        assert stopped[2:] == ["exit", "130"], (out, err)
        assert (tmp_path / "up.sigint").exists()


class TestRestoreRetryLoop:

    def test_raising_restore_worker_never_reports_success(self, monkeypatch):
        """The old queue-drain loop printed 'all VMs restored successfully'
        when a worker died before queue.put — it must retry, then raise
        SnapshotError after the final round (#85 item 3)."""
        from boxman.exceptions import SnapshotError
        monkeypatch.setattr("boxman.manager_parts.snapshots.time.sleep", lambda _s: None)
        mgr = _manager()
        mgr.provider.snapshot_restore.side_effect = RuntimeError("libvirt gone")
        mgr.provider.validate_snapshot.return_value = (True, [])
        ns = types.SimpleNamespace(snapshot_name="s1", vms="all", cluster=None)
        with pytest.raises(SnapshotError, match="gave up after 20 rounds"):
            mgr.snapshot_restore(ns)
        infos = [c.args[0] for c in mgr.logger.info.call_args_list if c.args]
        assert not any("all VMs restored successfully" in m for m in infos)
        errors = [c.args[0] for c in mgr.logger.error.call_args_list if c.args]
        assert any("libvirt gone" in m for m in errors)

    def test_the_give_up_message_says_why_each_vm_is_still_failing(self, monkeypatch):
        """A restore that refuses because its overlay backup could not be
        made (#164 CL-D1) is retried like any other failure. With only the
        VM names on the final line, twenty rounds of retries bury the one
        message that says what actually went wrong."""
        from boxman.exceptions import SnapshotError
        monkeypatch.setattr("boxman.manager_parts.snapshots.time.sleep", lambda _s: None)
        mgr = _manager()
        mgr.provider.snapshot_restore.side_effect = SnapshotError(
            "could not back up the snapshot overlays of vm01: "
            "No space left on device")
        mgr.provider.validate_snapshot.return_value = (True, [])
        ns = types.SimpleNamespace(snapshot_name="s1", vms="all", cluster=None)
        with pytest.raises(SnapshotError) as excinfo:
            mgr.snapshot_restore(ns)

        message = str(excinfo.value)
        assert "gave up after 20 rounds" in message
        assert "No space left on device" in message

    def test_a_failed_put_back_is_reported_without_being_retried(self, monkeypatch):
        """The revert has already run. Another round would run it again --
        the destructive half -- so a recovery failure leaves the loop at
        once and is reported on its own terms (#193 review, finding 4)."""
        from boxman.exceptions import SnapshotError, SnapshotRecoveryError
        monkeypatch.setattr("boxman.manager_parts.snapshots.time.sleep", lambda _s: None)
        mgr = _manager()
        mgr.provider.snapshot_restore.side_effect = SnapshotRecoveryError(
            "reverted, but 1 overlay(s) the revert deleted could not be put "
            "back. Finish by hand: mv -f /disks/a.qcow2.preserve /disks/a.qcow2")
        mgr.provider.validate_snapshot.return_value = (True, [])
        ns = types.SimpleNamespace(snapshot_name="s1", vms="all", cluster=None)
        with pytest.raises(SnapshotError) as excinfo:
            mgr.snapshot_restore(ns)

        message = str(excinfo.value)
        assert "could not put back" in message
        assert "mv -f" in message
        assert "gave up after 20 rounds" not in message
        # exactly one round: it never went back for another try
        infos = [c.args[0] for c in mgr.logger.info.call_args_list if c.args]
        assert sum(1 for m in infos if m.startswith("restore round")) == 1

    def test_a_mixed_batch_reports_the_retries_and_the_recovery_together(
        self, monkeypatch
    ):
        """Raising on the retry group first dropped the terminal VMs from
        the final message -- the ones carrying the manual recovery
        commands, and the most urgent outstanding work (#193 round 2)."""
        from boxman.exceptions import SnapshotError, SnapshotRecoveryError
        monkeypatch.setattr("boxman.manager_parts.snapshots.time.sleep", lambda _s: None)
        mgr = _manager()
        mgr.config["clusters"]["cluster_1"]["vms"] = {"node01": {}, "node02": {}}

        def restore(full_vm_name, _snap):
            if full_vm_name.endswith("node01"):
                raise SnapshotRecoveryError(
                    "could not put back the overlay; finish by hand: "
                    "mv -f /disks/a.qcow2.preserve /disks/a.qcow2")
            return False        # node02 just keeps failing, and is retried

        mgr.provider.snapshot_restore.side_effect = restore
        mgr.provider.validate_snapshot.return_value = (True, [])
        ns = types.SimpleNamespace(snapshot_name="s1", vms="all", cluster=None)
        with pytest.raises(SnapshotError) as excinfo:
            mgr.snapshot_restore(ns)

        message = str(excinfo.value)
        assert "gave up after 20 rounds" in message      # node02's retries
        assert "node02" in message
        assert "node01" in message                       # the terminal one
        assert "mv -f" in message                        # and what to run

    def test_a_container_failure_does_not_hide_the_recovery_instructions(
        self, monkeypatch
    ):
        """A failed docker-compose cluster used to raise before either
        libvirt group was reported, taking the manual recovery commands
        with it (#193 round 3)."""
        from boxman.exceptions import SnapshotError, SnapshotRecoveryError
        monkeypatch.setattr("boxman.manager_parts.snapshots.time.sleep", lambda _s: None)
        mgr = _manager()
        mgr.provider.snapshot_restore.side_effect = SnapshotRecoveryError(
            "could not put back the overlay; finish by hand: "
            "mv -fT /disks/a.qcow2.preserve /disks/a.qcow2")
        mgr.provider.validate_snapshot.return_value = (True, [])
        mgr._restore_dc_plan = lambda _plan: ["compose_cluster"]
        ns = types.SimpleNamespace(snapshot_name="s1", vms="all", cluster=None)
        with pytest.raises(SnapshotError) as excinfo:
            mgr.snapshot_restore(ns)

        message = str(excinfo.value)
        assert "compose_cluster" in message
        assert "mv -fT" in message


class TestUpdateParallelFailures:

    def test_dying_update_worker_lands_in_failed_summary(self, monkeypatch):
        """update()'s per-VM diff/apply batch runs through _run_parallel:
        a worker killed before queue.put must land in the failed summary,
        not vanish silently (#85 items 4/16)."""
        mgr = _manager()
        full = "bprj__demo__bprj_cluster_1_node01"
        monkeypatch.setattr(
            BoxmanManager, "_update_sessions_with_runtime", lambda self: None)
        monkeypatch.setattr(
            BoxmanManager, "ensure_shared_bridges", lambda self: None)
        monkeypatch.setattr(
            BoxmanManager, "reconcile_networks", lambda self, **kw: {})
        monkeypatch.setattr(
            BoxmanManager, "report_network_results", lambda self, r: None)
        monkeypatch.setattr(
            BoxmanManager, "_find_all_existing_project_vms",
            lambda self: [full])
        monkeypatch.setattr(
            BoxmanManager, "setup_ssh_access", lambda self, **kw: None)
        monkeypatch.setattr(
            BoxmanManager, "connect_info", lambda self: None)
        monkeypatch.setattr(
            BoxmanManager, "_update_single_vm", _dying_update_worker)
        ns = types.SimpleNamespace(
            dry_run=False, yes=True, recreate_networks=False)
        # the summary is still logged per VM, and the command now also fails:
        # reporting the failure and then exiting 0 was the defect
        with pytest.raises(ProvisionError, match="node01"):
            mgr.update(ns)
        errors = [c.args[0] for c in mgr.logger.error.call_args_list if c.args]
        assert any("failed" in msg and "node01" in msg for msg in errors)


def _big_payload_worker(size):
    # Returns more than a pipe buffer's worth of data. The old
    # join-then-drain loop deadlocked here: the child blocked in the queue
    # feeder waiting for the parent to read, the parent sat in join().
    return "x" * size


def _gated_big_payload_worker(gate, size):
    # The same, published only once the parent opens *gate*.
    gate.wait()
    return "x" * size


def _concurrency_probe(live, peak, lock, hold):
    """Track how many copies of this worker are alive at the same time."""
    import time
    with lock:
        live.value += 1
        peak.value = max(peak.value, live.value)
    time.sleep(hold)
    with lock:
        live.value -= 1
    return True


class TestParallelWorkerLimit:
    """The fan-out cap: one process per VM does not scale to a large
    cluster, so the window is bounded (and still overridable)."""

    def test_explicit_request_wins_over_env(self, monkeypatch):
        mgr = _manager()
        monkeypatch.setenv("BOXMAN_MAX_PARALLEL", "3")
        assert mgr._parallel_worker_limit(2, 10) == 2

    def test_env_override_is_used(self, monkeypatch):
        mgr = _manager()
        monkeypatch.setenv("BOXMAN_MAX_PARALLEL", "3")
        assert mgr._parallel_worker_limit(None, 10) == 3

    def test_default_is_capped_and_never_exceeds_batch(self, monkeypatch):
        mgr = _manager()
        monkeypatch.delenv("BOXMAN_MAX_PARALLEL", raising=False)
        assert mgr._parallel_worker_limit(None, 200) <= 8
        assert mgr._parallel_worker_limit(None, 2) == 2

    def test_non_positive_means_unbounded(self, monkeypatch):
        mgr = _manager()
        monkeypatch.delenv("BOXMAN_MAX_PARALLEL", raising=False)
        assert mgr._parallel_worker_limit(0, 50) == 50
        assert mgr._parallel_worker_limit(-1, 50) == 50

    def test_garbage_env_warns_and_falls_back(self, monkeypatch):
        mgr = _manager()
        monkeypatch.setenv("BOXMAN_MAX_PARALLEL", "lots")
        assert mgr._parallel_worker_limit(None, 200) <= 8
        mgr.logger.warning.assert_called()


class TestRunParallelScheduling:

    def test_large_payloads_do_not_deadlock(self):
        """Four 1 MiB payloads: every result must come back."""
        mgr = _manager()
        size = 1024 * 1024
        tasks = [(f"t{i}", _big_payload_worker, (size,)) for i in range(4)]
        results, failures = mgr._run_parallel(tasks, max_workers=2)
        assert failures == {}
        assert sorted(results) == ["t0", "t1", "t2", "t3"]
        assert all(len(v) == size for v in results.values())

    def test_concurrency_never_exceeds_the_limit(self):
        from multiprocessing import Lock, Value

        mgr = _manager()
        live = Value("i", 0)
        peak = Value("i", 0)
        lock = Lock()
        tasks = [
            (f"vm{i}", _concurrency_probe, (live, peak, lock, 0.15))
            for i in range(8)
        ]
        results, failures = mgr._run_parallel(tasks, max_workers=2)
        assert failures == {}
        assert len(results) == 8
        assert peak.value <= 2, f"peak concurrency was {peak.value}"

    def test_all_tasks_still_run_when_bounded(self):
        mgr = _manager()
        tasks = [(f"n{i}", _ok_worker, (i,)) for i in range(10)]
        results, failures = mgr._run_parallel(tasks, max_workers=3)
        assert failures == {}
        assert results == {f"n{i}": i for i in range(10)}
