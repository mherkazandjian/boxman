"""
Unit tests for boxman.providers.libvirt.storage_pools (#208): after boxman
removes a VM's files itself, the pools that listed them are refreshed.
"""

from __future__ import annotations

import hashlib
import os
from unittest.mock import MagicMock, patch

import pytest

from boxman.providers.libvirt.storage_pools import (
    POOL_NAME_MAX_BYTES,
    ensure_pool_on,
    refresh_pools_holding,
    set_autostart,
    workdir_pool_name,
)
from fakes.libvirt_pools import FakePools

pytestmark = pytest.mark.unit


def _result(stdout="", ok=True, stderr=""):
    return MagicMock(stdout=stdout, ok=ok, stderr=stderr)


def _virsh(pools, refresh_ok=True, list_ok=True):
    """*pools* maps pool name -> target path (``None``: unreadable XML)."""
    virsh = MagicMock()

    def execute(*args, **kwargs):
        if args[0] == "pool-list":
            return _result(stdout="".join(f"{p}\n" for p in pools),
                           ok=list_ok, stderr="error: no connection")
        if args[0] == "pool-dumpxml":
            path = pools[args[1]]
            if path is None:
                return _result(ok=False)
            return _result(stdout=f"<pool type='dir'><name>{args[1]}</name>"
                                  f"<target><path>{path}</path></target></pool>")
        if args[0] == "pool-refresh":
            return _result(ok=refresh_ok, stderr="error: refresh failed")
        raise AssertionError(args)

    virsh.execute.side_effect = execute
    return virsh


def _refreshes(virsh):
    return [c.args[1] for c in virsh.execute.call_args_list
            if c.args[0] == "pool-refresh"]


def test_only_the_pools_that_held_a_removed_file_are_refreshed(tmp_path):
    virsh = _virsh({"cluster_1": str(tmp_path / "c1"),
                    "templates": str(tmp_path / "tpl")})
    refreshed = refresh_pools_holding(
        virsh, [str(tmp_path / "c1" / "vm.qcow2"),
                str(tmp_path / "c1" / "vm.s1")])
    assert refreshed == ["cluster_1"]
    assert _refreshes(virsh) == ["cluster_1"]


def test_a_pool_reached_through_a_symlink_matches(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "alias").symlink_to(real, target_is_directory=True)
    virsh = _virsh({"cluster_1": str(tmp_path / "alias")})
    assert refresh_pools_holding(virsh, [str(real / "vm.qcow2")]) == [
        "cluster_1"]


def test_nothing_removed_asks_nothing():
    virsh = _virsh({})
    assert refresh_pools_holding(virsh, []) == []
    virsh.execute.assert_not_called()


def test_failures_are_warnings_not_errors(tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr("boxman.providers.libvirt.storage_pools.log.warning",
                        warnings.append)
    virsh = _virsh({"cluster_1": str(tmp_path), "broken": None},
                   refresh_ok=False)
    assert refresh_pools_holding(virsh, [str(tmp_path / "vm.qcow2")]) == []
    assert any("cluster_1" in w for w in warnings)
    assert any("broken" in w for w in warnings)


def test_an_unlistable_pool_set_is_a_warning(tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr("boxman.providers.libvirt.storage_pools.log.warning",
                        warnings.append)
    virsh = _virsh({"cluster_1": str(tmp_path)}, list_ok=False)
    assert refresh_pools_holding(virsh, [str(tmp_path / "vm.qcow2")]) == []
    assert warnings


class TestEnsurePoolOn:
    """A storage pool on a cluster's disk_snapshot_dir: without one, the
    overlays there cannot be read under ``use_sudo: false`` (#221), and
    every teardown keeps everything."""

    @staticmethod
    def _virsh(pools, active=None, define_ok=True, list_ok=True):
        """*pools*: name -> target path; *active*: the running ones (all
        by default)."""
        pools = dict(pools)
        running = set(pools) if active is None else set(active)
        virsh = MagicMock()

        def execute(*args, **kwargs):
            verb = args[0]
            if verb == "pool-list":
                names = pools if "--all" in args else running
                return _result(stdout="".join(f"{p}\n" for p in names),
                               ok=list_ok, stderr="error: no connection")
            if verb == "pool-dumpxml":
                return _result(stdout=f"<pool type='dir'><name>{args[1]}"
                                      f"</name><target><path>"
                                      f"{pools[args[1]]}</path></target>"
                                      f"</pool>")
            if verb == "pool-define-as":
                if define_ok:
                    pools[args[1]] = args[args.index("--target") + 1]
                return _result(ok=define_ok, stderr="error: define failed")
            if verb in ("pool-start", "pool-autostart"):
                if verb == "pool-start":
                    running.add(args[1])
                return _result()
            raise AssertionError(args)

        virsh.execute.side_effect = execute
        return virsh

    @staticmethod
    def _verbs(virsh, *wanted):
        return [c.args for c in virsh.execute.call_args_list
                if c.args[0] in wanted]

    def test_one_already_on_it_is_used_whatever_its_name(self, tmp_path):
        ov = tmp_path / "ov"
        ov.mkdir()
        virsh = self._virsh({"web": str(tmp_path / "web"), "mine": str(ov)})

        assert ensure_pool_on(virsh, str(ov), "bprj_ov") == "mine"
        assert self._verbs(virsh, "pool-define-as", "pool-start") == []

    def test_an_inactive_one_on_it_is_started(self, tmp_path):
        ov = tmp_path / "ov"
        ov.mkdir()
        virsh = self._virsh({"mine": str(ov)}, active=[])

        assert ensure_pool_on(virsh, str(ov), "bprj_ov") == "mine"
        assert self._verbs(virsh, "pool-start") == [("pool-start", "mine")]

    def test_with_none_one_is_defined_started_and_autostarted(self, tmp_path):
        ov = tmp_path / "ov"
        ov.mkdir()
        virsh = self._virsh({"web": str(tmp_path / "web")})

        assert ensure_pool_on(virsh, str(ov), "bprj_ov") == "bprj_ov"
        assert self._verbs(virsh, "pool-define-as", "pool-start",
                           "pool-autostart") == [
            ("pool-define-as", "bprj_ov", "dir", "--target", str(ov)),
            ("pool-start", "bprj_ov"),
            ("pool-autostart", "bprj_ov"),
        ]

    def test_a_pool_of_that_name_on_another_directory_is_not_taken(
            self, tmp_path):
        """A workdir ``.../ws/web`` and an overlay directory ``.../ov/web``
        share a basename, and a cluster's disk_snapshot_dir can move with a
        pool still on the old one: a pool found by name would not be on it.
        That one is left as it is, and the first free name is defined."""
        ov = tmp_path / "ov" / "web"
        ov.mkdir(parents=True)
        virsh = self._virsh({"web": str(tmp_path / "ws" / "web"),
                             "web_2": "/elsewhere"})

        assert ensure_pool_on(virsh, str(ov), "web") == "web_3"
        assert self._verbs(virsh, "pool-define-as") == [
            ("pool-define-as", "web_3", "dir", "--target", str(ov))]
        for verb in ("pool-destroy", "pool-undefine", "pool-delete"):
            assert self._verbs(virsh, verb) == []

    def test_one_on_it_spelled_alike_is_used(self, tmp_path):
        ov = tmp_path / "ov"
        ov.mkdir()
        virsh = self._virsh({"mine": f"{ov}/"})

        assert ensure_pool_on(virsh, str(ov), "bprj_ov") == "mine"

    @pytest.mark.parametrize("alias", ["symlink", "bind mount"])
    def test_one_on_it_only_under_another_spelling_gets_one_of_its_own(
            self, tmp_path, alias):
        """The chain reads find the pool on a file's directory by its
        spelling, and libvirt a volume by its path (#221): one on the same
        directory under another name serves neither."""
        ov = tmp_path / "ov"
        ov.mkdir()
        other = tmp_path / "alias"
        real_stat = os.stat
        if alias == "symlink":
            other.symlink_to(ov)
            looked_up = real_stat
        else:
            # a bind mount: another directory with ov's identity
            other.mkdir()

            def looked_up(path, *args, **kwargs):
                return real_stat(ov if str(path) == str(other) else path,
                                 *args, **kwargs)
        virsh = self._virsh({"mine": str(other)})

        with patch("boxman.providers.libvirt.storage_pools.os.stat",
                   side_effect=looked_up):
            pool = ensure_pool_on(virsh, str(ov), "bprj_ov")

        assert pool == "bprj_ov"
        assert self._verbs(virsh, "pool-define-as") == [
            ("pool-define-as", "bprj_ov", "dir", "--target", str(ov))]

    @pytest.mark.parametrize("alias", ["symlink", "bind mount"])
    def test_its_name_taken_on_it_under_another_spelling_gets_another(
            self, tmp_path, alias):
        """Defined on an alias by an earlier version, say: that pool serves
        no lookup by this spelling, and its name cannot be given again."""
        ov = tmp_path / "ov"
        ov.mkdir()
        other = tmp_path / "alias"
        real_stat = os.stat
        if alias == "symlink":
            other.symlink_to(ov)
            looked_up = real_stat
        else:
            other.mkdir()

            def looked_up(path, *args, **kwargs):
                return real_stat(ov if str(path) == str(other) else path,
                                 *args, **kwargs)
        virsh = self._virsh({"bprj_ov": str(other), "bprj_ov_2": "/elsewhere"})

        with patch("boxman.providers.libvirt.storage_pools.os.stat",
                   side_effect=looked_up):
            pool = ensure_pool_on(virsh, str(ov), "bprj_ov")

        assert pool == "bprj_ov_3"
        assert self._verbs(virsh, "pool-define-as") == [
            ("pool-define-as", "bprj_ov_3", "dir", "--target", str(ov))]

    @pytest.mark.skipif(os.geteuid() == 0,
                        reason="root searches a mode-000 directory")
    def test_one_whose_directory_cannot_be_looked_up_is_not_taken_for_it(
            self, tmp_path):
        """``hidden/link/../../ov``, ``link`` leading into ``actual/a/b``, is
        ``actual/ov``; under an unsearchable ``hidden``, ``realpath`` folds
        it as text into the directory asked for."""
        ov = tmp_path / "ov"
        ov.mkdir()
        (tmp_path / "actual" / "a" / "b").mkdir(parents=True)
        (tmp_path / "actual" / "ov").mkdir()
        hidden = tmp_path / "hidden"
        hidden.mkdir()
        (hidden / "link").symlink_to(tmp_path / "actual" / "a" / "b")
        virsh = self._virsh(
            {"other": os.path.join(hidden, "link", "..", "..", "ov")})
        hidden.chmod(0)
        try:
            pool = ensure_pool_on(virsh, str(ov), "bprj_ov")
        finally:
            hidden.chmod(0o700)

        assert pool == "bprj_ov"
        assert self._verbs(virsh, "pool-define-as") == [
            ("pool-define-as", "bprj_ov", "dir", "--target", str(ov))]

    def test_pools_that_cannot_be_listed_give_none(self, tmp_path):
        virsh = self._virsh({}, list_ok=False)

        assert ensure_pool_on(virsh, str(tmp_path), "bprj_ov") is None

    def test_a_definition_that_fails_gives_none(self, tmp_path):
        virsh = self._virsh({}, define_ok=False)

        assert ensure_pool_on(virsh, str(tmp_path), "bprj_ov") is None


class TestWorkdirPoolName:
    """The pool boxman defines on a cluster's workdir is named after the
    project and the cluster, not the workdir's basename, which every
    project's ``cluster_1`` shares (#277)."""

    def test_it_is_named_after_the_project_and_the_cluster(self):
        assert (workdir_pool_name("demo", "cluster_1")
                == "bprj__demo__bprj_cluster_1_workdir")

    def test_two_projects_with_a_cluster_1_get_two_names(self):
        assert (workdir_pool_name("demo", "cluster_1")
                != workdir_pool_name("other", "cluster_1"))

    @pytest.mark.parametrize("project, cluster", [
        ("team/demo", "cluster_1"),        # libvirt refuses a "/"
        ("demo", "cluster\n1"),            # ... and a newline
        ("demo", "cluster\x001"),          # no NUL passes to virsh
        ("d" * POOL_NAME_MAX_BYTES, "c"),  # /etc/libvirt/storage/<name>.xml
        ("é" * 100, "c"),                  # bytes, not characters
    ])
    def test_a_name_libvirt_could_not_hold_falls_back_to_a_digest(
            self, project, cluster):
        digest = hashlib.sha256(
            f"{project}/{cluster}".encode()).hexdigest()[:16]

        name = workdir_pool_name(project, cluster)

        assert name == f"bprj__{digest}_workdir"
        assert len(name.encode()) <= POOL_NAME_MAX_BYTES

    def test_the_longest_name_that_fits_is_kept(self):
        project = "d" * (POOL_NAME_MAX_BYTES - len("bprj____bprj_c_workdir"))

        assert (workdir_pool_name(project, "c")
                == f"bprj__{project}__bprj_c_workdir")

    def test_the_fallback_is_the_same_every_run_and_differs_per_cluster(self):
        assert (workdir_pool_name("team/demo", "a")
                == workdir_pool_name("team/demo", "a"))
        assert (workdir_pool_name("team/demo", "a")
                != workdir_pool_name("team/demo", "b"))


class TestSetAutostart:

    def test_one_already_set_is_left_as_it_is(self, tmp_path):
        virsh = FakePools()
        virsh.define("p", str(tmp_path), autostart=True)

        assert set_autostart(virsh, "p", str(tmp_path))
        assert virsh.verbs("pool-autostart") == []

    def test_one_not_set_is_set(self, tmp_path):
        virsh = FakePools()
        virsh.define("p", str(tmp_path), active=False)

        assert set_autostart(virsh, "p", str(tmp_path))
        assert virsh.verbs("pool-autostart") == [("pool-autostart", "p")]
        assert virsh.pools["p"].autostart

    def test_one_that_cannot_be_set_is_a_warning(self, tmp_path, monkeypatch):
        warnings = []
        monkeypatch.setattr(
            "boxman.providers.libvirt.storage_pools.log.warning",
            warnings.append)
        virsh = FakePools()
        virsh.define("p", str(tmp_path), persistent=False)

        assert not set_autostart(virsh, "p", str(tmp_path))
        assert any("p on" in w and "start with the host" in w
                   for w in warnings)
