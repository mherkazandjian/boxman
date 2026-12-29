"""
What a provider session is told of the project it works for.

A session reads its ``project_context`` (``boxman/project_context.py``): the
project's name, the project config's path, the runtime and the projects cache.
It never reads the manager. Whoever makes a session sets the context: the CLI
for each provider of the project, the manager for the sessions it makes on
demand and for ``create-templates``.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import pathlib

import pytest

import boxman
from boxman.config_cache import BoxmanCache
from boxman.exceptions import BoxmanError
from boxman.manager import BoxmanManager
from boxman.providers import create_session
from boxman.providers.libvirt.net import Network
from boxman.scripts import app
from conftest import project_context
from test_cluster_sessions import COMPOSE_FIRST, LIBVIRT_FIRST

SRC = pathlib.Path(boxman.__file__).parent


@pytest.fixture(params=["libvirt-first", "compose-first"])
def conf(request, tmp_path) -> str:
    """The project config of a mixed project, its ``provider:`` section in
    both orders."""
    path = tmp_path / "conf.yml"
    text = {"libvirt-first": LIBVIRT_FIRST,
            "compose-first": COMPOSE_FIRST}[request.param]
    path.write_text(text.replace("{ws}", str(tmp_path / "ws")))
    return str(path)


def _manager(conf: str | None, runtime: str = "local") -> BoxmanManager:
    """The manager as the CLI has it when it builds the sessions."""
    manager = BoxmanManager(config=conf)
    manager.load_app_config({})
    manager.runtime = runtime
    return manager


def _is_the_projects(context, manager, conf) -> None:
    assert context.project == "pairs"
    assert context.config_path == conf
    assert context.runtime_name == manager.runtime
    # the manager's own, not one like it: the runtime is bound to the project,
    # and what a session writes to the cache the manager reads
    assert context.runtime is manager.runtime_instance
    assert context.cache is manager.cache


class TestWhoSetsIt:

    def test_every_session_the_cli_builds_is_told_the_project(self, conf):
        manager = _manager(conf)
        app._build_sessions(manager, {}, ["libvirt", "docker-compose"])
        sessions = manager._get_sessions()
        assert set(sessions) == {"libvirt", "docker-compose"}
        for session in sessions.values():
            _is_the_projects(session.project_context, manager, conf)

    def test_so_is_each_session_the_manager_makes_on_demand(self, conf):
        manager = _manager(conf)
        made = [manager._dc_session("c2"), manager._viewer_session("c1"),
                manager._viewer_session("c2")]
        for session in made:
            _is_the_projects(session.project_context, manager, conf)

    def test_so_is_the_one_create_templates_makes(self, conf):
        manager = _manager(conf, runtime="docker")
        session = manager._libvirt_session_over(manager._libvirt_provider_config())
        _is_the_projects(session.project_context, manager, conf)
        # by the name it was given: the cache records and compares that one
        assert session.project_context.runtime_name == "docker"

    def test_import_image_has_no_project_to_tell(self):
        manager = _manager(None)
        manager.config = {"uri": "qemu:///system"}  # boxman.yml's block
        app._build_sessions(manager, {}, ["libvirt"])
        context = manager._get_sessions()["libvirt"].project_context
        assert (context.project, context.config_path) == (None, None)
        assert context.runtime is manager.runtime_instance
        assert context.cache is manager.cache

    def test_nothing_changes_it_once_it_is_made(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            project_context().project = "another"


class TestWhatASessionReads:

    def test_libvirt_runs_its_commands_where_the_projects_runtime_says(self, conf):
        manager = _manager(conf, runtime="docker-compose")
        manager.runtime_instance.bind_project(conf, manager.config)
        session = manager._libvirt_session_over({"use_sudo": False})
        session.update_provider_config_with_runtime()
        assert session.provider_config["runtime"] == "docker-compose"
        assert session.provider_config["runtime_container"] == (
            manager.runtime_instance.container_name)
        assert "pairs" in session.provider_config["runtime_container"]

    def test_a_network_is_recorded_under_the_project_and_the_manager_sees_it(
            self, conf):
        manager = _manager(conf)
        app._build_sessions(manager, {}, ["libvirt"])
        session = manager._get_sessions()["libvirt"]
        Network("net1", {"mode": "nat", "bridge": {"name": "virbr9"},
                         "ip": {"address": "10.5.3.1",
                                "netmask": "255.255.255.0"}},
                assign_new_bridge=False,
                provider_config=session.provider_config,
                project_context=session.project_context).update_network_cache()

        entry = manager.cache.projects["pairs"]
        assert entry["conf"] == conf
        assert entry["runtime"] == "local"
        assert entry["networks"]["net1"]["ip_address"] == "10.5.3.1"
        with open(manager.cache.projects_cache_file) as fobj:
            assert json.load(fobj)["pairs"] == entry

    def _with_two_cached_bridges(self, session, monkeypatch) -> None:
        """The docker runtime's other project holds virbr0, one of the local
        runtime virbr1, and libvirt has a network on neither."""
        session.project_context = project_context(
            "pairs", runtime_name="docker-compose")
        session.project_context.cache.projects = {
            "other": {"runtime": "docker-compose",
                      "networks": {"n": {"bridge_name": "virbr0"}}},
            "elsewhere": {"runtime": "local",
                          "networks": {"n": {"bridge_name": "virbr1"}}}}
        monkeypatch.setattr(Network, "_get_libvirt_bridges",
                            lambda self: set())

    def test_a_new_bridge_is_none_a_cached_project_of_the_runtime_holds(
            self, monkeypatch):
        # a failed read of the cache is a warning, and then virbr0 is free
        session = create_session("libvirt", {"provider": {"libvirt": {}}})
        self._with_two_cached_bridges(session, monkeypatch)
        network = Network("net1", {"mode": "nat"},
                          provider_config=session.provider_config,
                          project_context=session.project_context)
        assert network.bridge_name == "virbr1"

    def test_nor_one_another_boxman_has_recorded_since(self, monkeypatch):
        """The cache is read from its file for each choice: a boxman of another
        project may have written it since this one last did."""
        monkeypatch.setattr(Network, "_get_libvirt_bridges",
                            lambda self: set())
        ours, theirs = BoxmanCache(), BoxmanCache()
        ours.read_projects_cache()
        theirs.projects = {
            "other": {"runtime": "local",
                      "networks": {"n": {"bridge_name": "virbr0"}}}}
        theirs.write_projects_cache()

        network = Network("net1", {"mode": "nat"}, provider_config={},
                          project_context=project_context("pairs", cache=ours))
        assert network.bridge_name == "virbr1"

    def test_nor_is_the_one_a_plan_reserves_for_a_recreated_network(
            self, monkeypatch):
        session = create_session("libvirt", {"provider": {"libvirt": {}}})
        self._with_two_cached_bridges(session, monkeypatch)
        for name, answer in (
                ("exists", True), ("attached_domains", []), ("is_active", True),
                ("dump_xml", "<network><name>net1</name>"
                             "<forward mode='bridge'/><bridge name='br-lan'/>"
                             "</network>")):
            monkeypatch.setattr(Network, name,
                                lambda self, *a, _answer=answer, **k: _answer)
        monkeypatch.setattr(Network, "get_bridge_from_network",
                            staticmethod(lambda *a, **k: "br-lan"))
        plan = session.plan_network(name="net1", info={"mode": "nat"})
        assert plan["action"] == "recreate"
        assert plan["replacement_bridge_name"] == "virbr1"

    def test_compose_finds_the_builds_beside_the_project_config(self, conf):
        session = _manager(conf)._dc_session("c2")
        assert session._conf_dir() == os.path.dirname(conf)

    def test_compose_refuses_a_runtime_that_is_not_local(self, conf):
        session = _manager(conf, runtime="docker")._dc_session("c2")
        with pytest.raises(BoxmanError, match="docker"):
            session._require_local_runtime("c2")


class TestASessionMadeByItself:
    """One no project was named to: it works, and asks no project."""

    def test_libvirts_config_stays_as_it_is(self):
        session = create_session("libvirt", {"provider": {"libvirt": {}}})
        before = dict(session.provider_config)
        session.update_provider_config_with_runtime()
        assert session.project_context is None
        assert session.provider_config == before

    def test_compose_is_local_and_builds_from_the_current_directory(
            self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        session = create_session(
            "docker-compose", {"provider": {"docker-compose": {}}})
        session._require_local_runtime("c2")
        assert session._conf_dir() == str(tmp_path)


def _reads_a_manager(tree: ast.AST):
    """Each line that reads or sets a ``manager`` attribute, by a dot or by
    ``getattr`` and its like."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "manager":
            yield node.lineno
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in ("getattr", "setattr", "hasattr")
              and len(node.args) > 1
              and isinstance(node.args[1], ast.Constant)
              and node.args[1].value == "manager"):
            yield node.lineno


class TestNoSessionHoldsTheManager:

    def test_nothing_in_boxman_sets_or_reads_one(self):
        """The whole of ``src``, not only the providers: a session set the old
        way, ``session.manager = self``, would be told no project at all, and
        nothing would say so."""
        found = [f"{path.relative_to(SRC)}:{line}"
                 for path in sorted(SRC.rglob("*.py"))
                 for line in _reads_a_manager(ast.parse(path.read_text()))]
        assert not found

    def test_the_scan_sees_each_way(self):
        code = ("session.manager = self\nself.manager.cache\n"
                "getattr(self.manager, 'runtime')\ngetattr(session, 'manager')\n"
                "manager = BoxmanManager()\nmanager.runtime\n")
        assert sorted(set(_reads_a_manager(ast.parse(code)))) == [1, 2, 3, 4]
