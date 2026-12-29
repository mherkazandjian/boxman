"""
What every provider's session owes boxman, checked for each entry of
``PROVIDERS``.

Every session has the config surface ``ProviderSession`` asks for. What a
provider can do beyond bringing a cluster up and down is a capability its
spec declares, and a verb that needs one is refused for a cluster whose
provider lacks it (``test_capabilities.py``). The other half is here: a
capability a spec declares is backed by the session members ``src/`` calls
because of it. Nothing checked that before, and the doubles of the tests
were bare mocks that answer any name, so a spec could claim what its session
cannot do and every unit test would still pass.

The core of each scope, what a provider needs to bring a cluster up at all
(``clone_vm``, ``start_vm``, ``teardown_vm``... for libvirt; ``up_cluster``,
``down_cluster``... for docker-compose), is not a capability and not here.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from unittest.mock import call, patch

import pytest

from boxman.abstract.providers import ProviderSession
from boxman.providers import CAPABILITIES, PROVIDERS
from fakes.sessions import SURFACE, session_class, session_double
from test_capabilities import NOT_COMPOSE, PXE_BOOT, ROWS

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parent.parent / "src" / "boxman"

#: What declaring a capability commits a provider's session to, by the scope
#: the provider manages a cluster at (``ProviderSpec.scope``): the members
#: ``src/`` calls on a cluster's session only behind that capability. A
#: member also called where no capability is asked for (``define_network``
#: by ``provision`` for every VM cluster, ``vm_exists`` when answer media is
#: discarded) is the scope's core, not the capability's. A scope a
#: capability has no entry for is one ``src/`` gives it no work at: a
#: provider of that scope must not declare it.
#:
#: Derived from the code: the verbs whose ``VERBS`` row names the
#: capability (``scripts/app.py``), and the checks inside verbs that need
#: none (``cluster_can``, ``_vm_can``, ``_has_networks``,
#: ``_networks_session``).
IMPLIES: dict[str, dict[str, frozenset[str]]] = {
    "snapshots": {
        # snapshot take / list / restore / delete (``manager_parts/
        # snapshots.py``): a VM's snapshots, and the managed save a take or
        # a restore refuses (``_vm_can(..., 'snapshots')``); a take makes
        # the snapshot directories it writes to, and a pool on a
        # ``disk_snapshot_dir``
        "vm": frozenset({
            "snapshot_take", "snapshot_list", "snapshot_restore",
            "snapshot_delete", "get_latest_snapshot", "validate_snapshot",
            "snapshot_has_memory", "has_managed_save",
            "ensure_memory_snapshot_dir", "ensure_disk_snapshot_dir"}),
        # the same verbs, for a cluster snapshotted as a whole
        "cluster": frozenset({
            "snapshot_take_cluster", "snapshot_list_cluster",
            "snapshot_restore_cluster", "snapshot_delete_cluster",
            "snapshot_resolve_cluster", "validate_snapshot_cluster"}),
    },
    "snapshot-chains": {
        # snapshot log, snapshot collapse (its worker, collapse_vm, builds
        # the libvirt managers it needs), and snapshot prune (its plan and
        # its removal, ``providers/libvirt/prune_plan.py``)
        "vm": frozenset({
            "snapshot_log_data", "collapse_vm", "prune_plan", "prune_apply"}),
    },
    "networks": {
        # ``reconcile_networks``, the isolation rules, the pruning of
        # orphans, the config-only check (``manager_parts/networks.py``) and
        # the record of a hooked up (``manager_parts/hooks.py``), each behind
        # ``_has_networks`` or ``_networks_session``
        "vm": frozenset({
            "plan_network", "start_network", "apply_network_live_plan",
            "reattach_domain_network", "reconcile_network_isolation",
            "network_attached_domains", "live_network_state",
            "network_bridges", "validate_networks", "network_uuids"}),
    },
    "update": {
        # update (``_update_single_vm``, ``manager_parts/vms.py``): one VM's
        # diff and changes are the session's, which runs them with members
        # of its own (``providers/libvirt/vm_update.py``)
        "vm": frozenset({"update_vm"}),
    },
    "storage": {
        # storage df / trim / compact, storage compress-snapshots, the
        # storage pools on the trees destroy removes (``_libvirt_sessions``,
        # ``manager_parts/flows.py``), and the gates of storage pools
        # --prune, on the session it makes as create-templates does
        # (``_libvirt_session_over``, ``manager_parts/storage_pools.py``)
        "vm": frozenset({"storage", "vm_disk_paths", "compact_vm",
                         "compress_snapshots_memory", "pools_on_trees",
                         "retire_pools", "pool_target_status", "pool_stale",
                         "pool_not_prunable"}),
    },
    "images": {
        # ``ensure_templates_exist`` (``manager_parts/images.py``), whose
        # template users are the clusters with ``images``, and the template
        # build it and create-templates run (``_create_templates_impl``)
        "vm": frozenset({"template_disks_present", "template_builder"}),
    },
    "install-media": {
        # pxe-boot (``manager_parts/images.py``), and the eject of
        # install-only media (``cluster_can(..., 'install-media')``,
        # ``manager_parts/vms.py``)
        "vm": frozenset({
            "set_boot_order", "restore_boot_order", "wait_for_ssh",
            "shutdown_and_wait", "eject_install_media"}),
    },
    "units": {
        # which VMs exist and their states, for up, the teardown's
        # confirmation and ps (``_unit_sessions``, ``_sessions_of_vms``),
        # and their UUIDs, for the record of a hooked up
        # (``project_inventory``, ``manager_parts/hooks.py``)
        "vm": frozenset({"unit_names", "unit_states", "unit_uuids"}),
    },
}

#: The members ``ProviderSession`` asks for.
PROTOCOL = frozenset({
    "provider_config", "uri", "use_sudo", "update_provider_config",
    "update_provider_config_with_runtime", "validate_provider_config"})

DECLARED = [(name, capability) for name, spec in PROVIDERS.items()
            for capability in sorted(spec.capabilities)]


def backs(cls: type, member: str) -> bool:
    """Whether *cls* has *member* as something that does its work: a method
    or a property. A stand-in for an operation not built yet (VirtualBox's
    ``_NotBuiltYet``, which raises when called) is not one."""
    try:
        found = inspect.getattr_static(cls, member)
    except AttributeError:
        return False
    return isinstance(found, (staticmethod, classmethod, property)) or (
        inspect.isfunction(found))


class TestTheMap:

    def test_it_says_what_each_capability_implies(self):
        assert set(IMPLIES) == CAPABILITIES

    def test_its_scopes_are_the_scopes_providers_have(self):
        scopes = {spec.scope for spec in PROVIDERS.values()}
        assert {scope for entry in IMPLIES.values() for scope in entry} <= scopes

    @pytest.mark.parametrize("member", sorted(
        {member for entry in IMPLIES.values() for members in entry.values()
         for member in members}))
    def test_every_member_it_names_is_one_src_calls(self, member):
        """So the map does not keep a member the code has stopped asking
        for. Outside ``providers/``, where the manager asks a session."""
        pattern = re.compile(rf"\.{member}\b")
        callers = [path for path in SRC.rglob("*.py")
                   if "providers" not in path.relative_to(SRC).parts
                   and pattern.search(path.read_text(encoding="utf-8"))]
        assert callers, f"no module outside providers/ names .{member}"

    def test_the_protocol_is_the_one_providers_satisfy(self):
        attrs = getattr(ProviderSession, "__protocol_attrs__", None)
        if attrs is None:
            pytest.skip("this Python does not list a protocol's members")
        assert set(attrs) == PROTOCOL


@pytest.mark.parametrize("name", sorted(PROVIDERS))
class TestEveryProviderSession:

    def test_has_the_protocol(self, name):
        cls = session_class(name)
        assert {member for member in PROTOCOL if backs(cls, member)} == PROTOCOL

    def test_has_the_config_surface_a_new_session_should(self, name):
        cls = session_class(name)
        block = {"use_sudo": True, "a_key": 1}
        session = PROVIDERS[name].factory({"provider": {cls.provider_key: block}})
        assert isinstance(session, ProviderSession)
        assert session.provider_config == block
        assert session.provider_config is not block
        assert session.use_sudo is True
        assert session.uri == cls.default_uri
        session.update_provider_config({"uri": "x:///y", "a_key": 2})
        assert (session.uri, session.provider_config["a_key"]) == ("x:///y", 2)

    def test_its_hooks_do_nothing_to_a_config_with_nothing_to_add(self, name):
        session = PROVIDERS[name].factory({})
        assert session.update_provider_config_with_runtime() is None
        assert session.validate_provider_config() is None
        assert session.provider_config == {}

    def test_declares_only_what_has_a_meaning_at_its_scope(self, name):
        spec = PROVIDERS[name]
        assert {capability for capability in spec.capabilities
                if spec.scope not in IMPLIES[capability]} == set()


@pytest.mark.parametrize("name, capability", DECLARED,
                         ids=[f"{name}-{capability}" for name, capability in DECLARED])
def test_a_declared_capability_is_backed_by_what_it_implies(name, capability):
    cls = session_class(name)
    implied = IMPLIES[capability].get(PROVIDERS[name].scope, frozenset())
    assert sorted(member for member in implied if not backs(cls, member)) == []


#: the refusal tests of ``test_capabilities.py`` that each provider is run
#: through, by the rows of the verb table they run: a provider's project is
#: refused each verb that needs what it lacks
REFUSED = {
    "libvirt": [],
    "virtualbox": ROWS + [PXE_BOOT],
    "docker-compose": NOT_COMPOSE + [PXE_BOOT],
}


@pytest.mark.parametrize("name", sorted(PROVIDERS))
def test_the_gates_refusals_are_tested_for_all_it_lacks(name):
    """``TestNoSelectedClusterHasIt`` and ``TestPxeBoot`` run a project of
    one provider through each verb it should be refused. They are written
    per provider; this holds them to the specs, so a capability a spec gains
    or loses, or a provider added, is a refusal test changed too."""
    assert name in REFUSED, f"no refusal test runs a {name} project"
    lacks = {row.handler for row in ROWS + [PXE_BOOT]
             if row.capability not in PROVIDERS[name].capabilities}
    assert {row.handler for row in REFUSED[name]} == lacks


def test_virtualbox_is_the_config_surface_and_operations_not_built_yet():
    """Phase 1. Its operations refuse by name and phase
    (``test_virtualbox_provider.py``), its spec declares nothing
    (``test_capabilities.py``); here, it has no other member that works."""
    cls = session_class("virtualbox")
    working = {member for member in dir(cls) if not member.startswith("_")
               and backs(cls, member)}
    # ``storage`` is a property that refuses when it is asked for
    assert working - PROTOCOL == {"storage"}


# --- the doubles (``tests/fakes/sessions.py``) -------------------------------

#: a call each class's method would not take
WRONG_CALL = {
    "libvirt": ("start_vm", ("vm01", "an argument too many")),
    "docker-compose": ("up_cluster", ("c1",)),
    "virtualbox": ("update_provider_config", ({}, "an argument too many")),
}


@pytest.mark.parametrize("name", sorted(PROVIDERS))
class TestTheSessionDouble:

    def test_has_what_the_class_has_and_no_more(self, name):
        double = session_double(name)
        cls = session_class(name)
        for member in dir(cls):
            if not member.startswith("__"):
                getattr(double, member)
        with pytest.raises(AttributeError):
            getattr(double, "no_such_member")  # noqa: B009 - the name is the point

    def test_refuses_a_call_the_real_method_would(self, name):
        assert name in WRONG_CALL, f"no wrong call written for {name}"
        method, arguments = WRONG_CALL[name]
        with pytest.raises(TypeError):
            getattr(session_double(name), method)(*arguments)

    def test_is_taken_for_its_class_and_for_a_session(self, name):
        double = session_double(name)
        assert isinstance(double, session_class(name))
        assert isinstance(double, ProviderSession)

    def test_its_config_surface_is_a_real_one(self, name):
        cls = session_class(name)
        double = session_double(name, {"use_sudo": True})
        assert double.provider_config == {"use_sudo": True}
        assert (double.use_sudo, double.uri) == (True, cls.default_uri)
        double.provider_config = {"uri": "x:///y"}
        assert (double.use_sudo, double.uri) == (False, "x:///y")
        double.use_sudo = True
        assert double.provider_config == {"uri": "x:///y", "use_sudo": True}
        assert double.project_context is None

    def test_no_two_share_a_surface(self, name):
        one, other = session_double(name), session_double(name)
        one.provider_config["use_sudo"] = True
        one.uri = "x:///y"
        assert (other.use_sudo, other.uri) == (False, session_class(name).default_uri)
        assert set(SURFACE) <= set(dir(type(one)))

    def test_records_its_members_calls_as_its_own(self, name):
        double = session_double(name)
        double.update_provider_config({"a": 1})
        double.update_provider_config_with_runtime()
        assert double.mock_calls == [
            call.update_provider_config({"a": 1}),
            call.update_provider_config_with_runtime()]
        double.update_provider_config.assert_called_once_with({"a": 1})

    def test_resets_as_a_mock_does(self, name):
        double = session_double(name)
        double.validate_provider_config.return_value = "an answer"
        double.update_provider_config_with_runtime.side_effect = [None]
        double.validate_provider_config()
        double.reset_mock()
        assert double.mock_calls == []
        assert double.validate_provider_config.call_count == 0
        assert double.validate_provider_config.return_value == "an answer"
        double.reset_mock(return_value=True, side_effect=True)
        assert double.validate_provider_config() is (
            double.validate_provider_config.return_value)
        assert double.validate_provider_config.return_value != "an answer"
        assert double.update_provider_config_with_runtime.side_effect is None


def test_the_double_runs_a_member_that_only_asks_the_session():
    """``update_vm`` runs its own body, with the double as the session: the
    members it asks are the double's to answer, and its own call is
    recorded. Every other member is a mock."""
    double = session_double("libvirt")
    args = ("vm01", "full", {}, "/wd", "finish", "queue")
    with patch("boxman.providers.libvirt.vm_update.update_vm") as body:
        double.update_vm(*args, dry_run=True)
    body.assert_called_once_with(
        double, *args, dry_run=True, allow_restart=False,
        force_restart=False, install_done=False)
    double.update_vm.assert_called_once_with(*args, dry_run=True)
    double.reset_mock(side_effect=True)
    with patch("boxman.providers.libvirt.vm_update.update_vm") as body:
        double.update_vm(*args)
    body.assert_called_once()
    assert double.start_vm("vm01") is double.start_vm.return_value


def test_the_double_runs_the_teardown_against_itself():
    """``teardown_vm`` runs its own body too: the teardown is built with the
    double's logger and the readers it is handed, in their order, and run
    with the double as the session; its own call is recorded."""
    double = session_double("libvirt")
    readers = {name: object() for name in (
        "cluster_workdirs", "cluster_disk_snapshot_dirs",
        "cluster_memory_snapshot_dirs", "split_workdirs", "collect_workdirs")}
    with patch("boxman.providers.libvirt.vm_teardown.VMTeardown") as body:
        double.teardown_vm("full", ["/wd"], None, **readers)
    body.assert_called_once_with(double.logger, *readers.values())
    body.return_value._teardown_vm.assert_called_once_with(
        double, "full", ["/wd"], None)
    double.teardown_vm.assert_called_once_with("full", ["/wd"], None,
                                               **readers)


def test_the_double_runs_the_storage_workers_against_itself():
    """``collapse_vm`` and ``compact_vm`` run their own bodies: each worker
    is given the double's provider config and the VM's arguments, in their
    order; each call is recorded."""
    double = session_double("libvirt")
    vm = ("full", "/wd", {"disks": []})
    collapse = tuple(object() for _ in range(3))
    compact = tuple(object() for _ in range(4))
    with patch("boxman.providers.libvirt.storage_workers.StorageWorkers") as body:
        double.collapse_vm(*vm, *collapse)
        double.compact_vm(*vm, *compact)
    body._collapse_one_vm.assert_called_once_with(
        double.provider_config, *vm, *collapse)
    body._compact_one_vm.assert_called_once_with(
        double.provider_config, *vm, *compact)
    double.collapse_vm.assert_called_once_with(*vm, *collapse)
    double.compact_vm.assert_called_once_with(*vm, *compact)


def test_the_double_reaches_vm_disk_paths_where_it_is_defined(monkeypatch):
    """``vm_disk_paths`` imports ``storage.vm_disk_paths`` when it is
    called, so a patch there reaches it, on the double too."""
    double = session_double("libvirt")
    monkeypatch.setattr("boxman.providers.libvirt.storage.vm_disk_paths",
                        lambda workdir, vm, info: [workdir, vm, info])
    assert double.vm_disk_paths("/wd", "full", {"a": 1}) == [
        "/wd", "full", {"a": 1}]


def test_the_double_runs_the_snapshot_dirs_against_itself():
    """The two snapshot directory members build the moved code with the
    double's logger and what they are handed, the disk member with the
    double as its session, and run it."""
    double = session_double("libvirt")
    config, readers = object(), object()
    with patch("boxman.providers.libvirt.snapshot_dirs.SnapshotDirs") as body:
        made = double.ensure_memory_snapshot_dir("/mem", config=config)
        double.ensure_disk_snapshot_dir(
            "/ov", "c1", {(1, 2)}, config=config,
            cluster_memory_snapshot_dirs=readers)
    assert body.call_args_list == [
        call(double.logger, config),
        call(double.logger, config, readers, double)]
    assert made is body.return_value._ensure_memory_snapshot_dir.return_value
    body.return_value._ensure_memory_snapshot_dir.assert_called_once_with(
        "/mem")
    body.return_value._ensure_disk_snapshot_dir.assert_called_once_with(
        "/ov", "c1", {(1, 2)})


def test_the_double_runs_the_prune_plan_against_itself():
    """``prune_plan`` builds the moved plan with what the verb read of the
    project, in its order, and runs it on the double; ``prune_apply``
    builds it with the byte formatter alone and removes through the
    double."""
    double = session_double("libvirt")
    readers = {name: object() for name in (
        "config", "vm_clusters", "cluster_disk_snapshot_dir",
        "cluster_memory_snapshot_dir", "split_workdirs", "format_bytes",
        "app_config")}
    args = tuple(object() for _ in range(7))
    chosen, waiting = object(), object()
    with patch("boxman.providers.libvirt.prune_plan.PrunePlan") as body:
        planned = double.prune_plan(*args, **readers)
        double.prune_apply(chosen, waiting,
                           format_bytes=readers["format_bytes"])
    assert body.call_args_list == [
        call(*readers.values()), call(format_bytes=readers["format_bytes"])]
    assert planned is body.return_value._plan.return_value
    body.return_value._plan.assert_called_once_with(double, *args)
    body.return_value._prune_now.assert_called_once_with(
        double, chosen, waiting)


def test_the_double_runs_the_pools_of_destroy_against_itself():
    """``pools_on_trees`` and ``retire_pools`` run the moved code on the
    double."""
    double = session_double("libvirt")
    trees, pools = ["/ws"], [object()]
    with patch("boxman.providers.libvirt.storage_pools.PoolsOnTrees") as body:
        found = double.pools_on_trees(trees)
        double.retire_pools(pools)
    assert body.call_args_list == [call(double), call(double)]
    assert found is body.return_value._pools_on_trees.return_value
    body.return_value._pools_on_trees.assert_called_once_with(trees)
    body.return_value._retire_pools_on_removed_dirs.assert_called_once_with(
        pools)


def test_the_double_runs_the_pool_gates_against_itself():
    """The three gates of ``storage pools --prune`` run the moved code on
    the double: a target is ``gone`` by the double's absence probe, and
    ``there`` by a probe over its provider config (one of its own here,
    so that an empty one would not pass) that never uses ``sudo``."""
    from boxman.providers.libvirt.storage_pools import Pool
    provider = {"uri": "qemu+ssh://host/system", "use_sudo": True}
    double = session_double("libvirt", provider)
    gone, there, rbd = (
        Pool(name, "uuid", kind, target, True, True) for name, kind, target in
        (("gone", "dir", "/gone"), ("there", "dir", "/there"),
         ("ceph", "rbd", None)))
    double.path_absent.side_effect = lambda path: path == "/gone"
    with patch("boxman.providers.libvirt.storage_pools.LibVirtCommandBase"
               ) as probe:
        probe.return_value.execute_shell.return_value.ok = True
        probe.return_value.execute_shell.return_value.stdout = (
            "boxman-pool-target-there\n")
        status = double.pool_target_status([gone, there, rbd])
    assert status == {"gone": "gone", "there": "there", "ceph": "-"}
    probe.assert_called_once_with(override_config_use_sudo=False,
                                  provider_config=provider)
    assert [double.pool_stale(pool, status) for pool in (gone, there, rbd)
            ] == [True, False, False]
    assert double.pool_not_prunable(gone, status, {}) is None
    assert double.pool_not_prunable(gone, status, {"gone": ["vm1"]}) == (
        "vm1 name(s) it in a volume disk")
    assert double.pool_not_prunable(there, status, {}) == (
        "its directory /there is still there")
