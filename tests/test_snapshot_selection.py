"""
Tests for BoxmanManager._select_vm_targets — the --cluster / --vms selector
that scopes snapshot take/restore/delete to a single cluster or VM in a
multi-cluster project.
"""

import types
from unittest.mock import MagicMock

import pytest

from boxman.exceptions import ConfigError
from conftest import make_bare_manager
from fakes.sessions import session_double


def _manager():
    mgr = make_bare_manager({
        "project": "demo",
        "clusters": {
            "cluster_1": {
                "workdir": "/tmp/ws/c1",
                "vms": {"service01": {}, "node01": {}},
            },
            "cluster_2": {
                "workdir": "/tmp/ws/c2",
                "vms": {"service01": {}, "node01": {}},
            },
        },
    })
    return mgr


def _select(mgr, **kwargs):
    ns = types.SimpleNamespace(**kwargs)
    return [(c, v) for _full, c, v, _wd in mgr._select_vm_targets(ns)]


class TestSelectVmTargets:

    def test_default_selects_every_vm(self):
        mgr = _manager()
        assert _select(mgr, cluster=None, vms="all") == [
            ("cluster_1", "service01"),
            ("cluster_1", "node01"),
            ("cluster_2", "service01"),
            ("cluster_2", "node01"),
        ]

    def test_missing_attrs_default_to_all(self):
        """No --cluster/--vms on the namespace → whole project (back-compat)."""
        mgr = _manager()
        ns = types.SimpleNamespace()
        targets = mgr._select_vm_targets(ns)
        assert len(targets) == 4

    def test_cluster_filter(self):
        mgr = _manager()
        assert _select(mgr, cluster="cluster_2", vms="all") == [
            ("cluster_2", "service01"),
            ("cluster_2", "node01"),
        ]

    def test_vms_filter_matches_bare_name_across_clusters(self):
        mgr = _manager()
        assert _select(mgr, cluster=None, vms="node01") == [
            ("cluster_1", "node01"),
            ("cluster_2", "node01"),
        ]

    def test_vms_filter_matches_qualified_name(self):
        mgr = _manager()
        assert _select(mgr, cluster=None, vms="cluster_2_service01") == [
            ("cluster_2", "service01"),
        ]

    def test_cluster_and_vms_compose(self):
        mgr = _manager()
        assert _select(mgr, cluster="cluster_1", vms="node01") == [
            ("cluster_1", "node01"),
        ]

    def test_csv_vms_filter(self):
        mgr = _manager()
        got = _select(mgr, cluster="cluster_1", vms="service01,node01")
        assert got == [("cluster_1", "service01"), ("cluster_1", "node01")]

    def test_full_vm_name_is_project_and_cluster_scoped(self):
        mgr = _manager()
        ns = types.SimpleNamespace(cluster="cluster_2", vms="node01")
        targets = mgr._select_vm_targets(ns)
        full, cname, vname, workdir = targets[0]
        assert full == "bprj__demo__bprj_cluster_2_node01"
        assert (cname, vname) == ("cluster_2", "node01")
        assert workdir == "/tmp/ws/c2"

    def test_unknown_cluster_raises(self):
        mgr = _manager()
        with pytest.raises(ConfigError, match="cluster 'nope' not found"):
            _select(mgr, cluster="nope", vms="all")

    def test_unmatched_vms_filter_returns_empty(self):
        """A VM the project has, in another cluster than ``--cluster``,
        is not selected, and not refused."""
        mgr = _manager()
        assert _select(mgr, cluster="cluster_2", vms="cluster_1_node01") == []

    def test_a_name_no_vm_has_is_refused(self):
        """It selected nothing, and the command did nothing and exited 0."""
        mgr = _manager()
        with pytest.raises(ConfigError, match=(
                r"^--vms: this project has no VM named 'ghost', 'nope'$")):
            _select(mgr, cluster=None, vms="node01,nope,ghost")

    def test_a_name_is_known_by_its_providers_spec(self):
        """A VM of a provider whose units are VMs (scope ``vm``) is known,
        VirtualBox's as libvirt's; a docker-compose box is no VM."""
        mgr = make_bare_manager({
            "project": "demo",
            "clusters": {
                "c1": {"workdir": "/tmp/ws/c1", "vms": {"vm01": {}}},
                "c2": {"provider": "virtualbox", "workdir": "/tmp/ws/c2",
                       "vms": {"vm02": {}}},
                "c3": {"provider": "docker-compose", "workdir": "/tmp/ws/c3",
                       "boxes": {"web": {}}},
            },
        })
        assert _select(mgr, cluster=None, vms="vm02") == [("c2", "vm02")]
        with pytest.raises(ConfigError, match="no VM named 'web'"):
            _select(mgr, cluster=None, vms="web")


class TestSnapshotDeleteScoping:
    """
    snapshot_delete runs in the main process, so it provides an end-to-end
    check that a real snapshot operation honors the --cluster/--vms selector
    (take/restore share the same _select_vm_targets path).
    """

    def _manager_with_provider(self):
        mgr = _manager()
        mgr.provider = session_double()
        mgr.logger = MagicMock()
        return mgr

    def test_delete_scoped_to_one_cluster(self):
        mgr = self._manager_with_provider()
        ns = types.SimpleNamespace(
            snapshot_name="s1", cluster="cluster_2", vms="all")
        mgr.snapshot_delete(ns)
        deleted = {c.args[0] for c in mgr.provider.snapshot_delete.call_args_list}
        assert deleted == {
            "bprj__demo__bprj_cluster_2_service01",
            "bprj__demo__bprj_cluster_2_node01",
        }

    def test_delete_whole_project_by_default(self):
        mgr = self._manager_with_provider()
        ns = types.SimpleNamespace(snapshot_name="s1")
        mgr.snapshot_delete(ns)
        assert mgr.provider.snapshot_delete.call_count == 4

    def test_delete_no_match_is_noop(self):
        mgr = self._manager_with_provider()
        ns = types.SimpleNamespace(
            snapshot_name="s1", cluster="cluster_2", vms="cluster_1_node01")
        mgr.snapshot_delete(ns)
        mgr.provider.snapshot_delete.assert_not_called()
