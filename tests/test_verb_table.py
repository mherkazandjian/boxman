"""
The verb table in ``scripts/app.py``: every handler the parser can set has
exactly one row, every row has a handler, and a row says only what the
pipeline knows how to do.

What a row's setup *does* is pinned, sub-command by sub-command, in
``test_cli_setup_order.py``.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import sys

import pytest

from boxman.manager import BoxmanManager
from boxman.scripts import app, cli_parser
from boxman.scripts.app import VERBS, Needs, Verb


def _leaves() -> dict[str, argparse.ArgumentParser]:
    """Every sub-command that takes no further sub-command, by its name as
    typed."""
    argv, sys.argv = sys.argv, ["boxman"]
    try:
        parser = cli_parser.parse_args()
    finally:
        sys.argv = argv
    leaves = {}

    def walk(sub, path):
        groups = [action for action in sub._actions
                  if isinstance(action, argparse._SubParsersAction)]
        if not groups:
            leaves[" ".join(path)] = sub
        for action in groups:
            for name, child in action.choices.items():
                walk(child, [*path, name])
    walk(parser, [])
    return leaves


LEAVES = _leaves()
HANDLERS = {name: leaf.get_default("handler") for name, leaf in LEAVES.items()}


class TestTheParserAndTheTableAgree:

    def test_every_sub_command_sets_a_handler(self):
        assert [name for name, handler in HANDLERS.items()
                if not handler] == []

    def test_every_handler_the_parser_sets_has_a_row(self):
        assert sorted(set(HANDLERS.values()) - set(VERBS)) == []

    def test_every_row_is_set_by_a_sub_command(self):
        assert sorted(set(VERBS) - set(HANDLERS.values())) == []

    def test_no_handler_has_two_rows(self):
        """The table is written out, one row a handler: a name twice in a
        dict would be one row silently replacing the other."""
        tree = ast.parse(inspect.getsource(app))
        (table,) = [node.value for node in tree.body
                    if isinstance(node, ast.AnnAssign)
                    and getattr(node.target, "id", None) == "VERBS"]
        assert isinstance(table, ast.Dict)
        # a None key is a ``**`` unpacking, whose names are not on the page
        assert all(isinstance(key, ast.Constant) and isinstance(key.value, str)
                   for key in table.keys)
        names = [key.value for key in table.keys]
        assert sorted(names) == sorted(set(names))
        assert set(names) == set(VERBS)

    def test_the_allowlist_is_the_table(self):
        assert app._CLI_HANDLERS == frozenset(VERBS)


class TestEveryRow:

    @pytest.mark.parametrize("name", sorted(VERBS))
    def test_names_a_public_method_of_the_manager(self, name):
        assert not name.startswith("_")
        assert inspect.isfunction(inspect.getattr_static(BoxmanManager, name))

    @pytest.mark.parametrize("name", sorted(VERBS))
    def test_says_only_what_its_level_can_do(self, name):
        verb = VERBS[name]
        assert isinstance(verb.needs, Needs)
        assert verb.project in ("required", "optional", "none")
        # the steps a handler may do without are steps of READY
        assert verb.skip <= {"reconcile", "ensure_ready"}
        if verb.skip:
            assert verb.needs >= Needs.READY
        # a handler with no project, or only maybe one, has none to check
        if verb.refuses_empty_project or verb.precheck is not None:
            assert verb.needs >= Needs.PROJECT and verb.project == "required"
        if verb.extra is not None:
            assert verb.needs >= Needs.APP
        if verb.providers is not Verb(Needs.SESSIONS).providers:
            assert verb.needs is Needs.SESSIONS
        # without a project a viewer asks this host's libvirt; nothing says
        # what a working verb would do
        if verb.project == "optional":
            assert verb.needs is Needs.RUNTIME
        if verb.project == "none":
            assert verb.needs >= Needs.APP


class TestTheLevels:

    def test_each_includes_the_ones_before_it(self):
        assert list(Needs) == sorted(Needs)
        assert [level.name for level in Needs] == [
            "NOTHING", "PROJECT", "APP", "RUNTIME", "READY", "SESSIONS"]

    def test_a_row_cannot_be_changed_in_place(self):
        with pytest.raises(AttributeError):
            VERBS["up"].needs = Needs.NOTHING
