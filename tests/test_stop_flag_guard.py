"""
The guard in ``tests/conftest.py`` for the shell's stop
(``boxman.utils.shell._STOPPING`` and what goes with it): a test that leaves
it on fails at its teardown, and the test after it starts with it off.

A stop ends when the main thread next runs a command. A test whose commands
are faked runs none, so one that began a stop left it on for every test
after it, and the first of those to run a command on another thread ended
the session with ``KeyboardInterrupt``.
"""

import pytest
from tests import conftest

from boxman.utils import shell

pytest_plugins = ["pytester"]
pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _the_stop_is_off_afterwards():
    """An inner session runs in this process, on the same shell module."""
    assert not shell._STOPPING.is_set()
    yield
    assert not (shell._STOPPING.is_set() or shell._HURRY.is_set()
                or shell._stop_by_a_signal)


_SESSION = """
import pytest
from boxman.utils import shell


def test_a_stop_left_on_fails_the_test():
    shell.stop_commands()


def test_the_test_after_it_starts_with_it_off():
    assert not shell._STOPPING.is_set()


def test_a_stop_that_is_ended_passes():
    shell.stop_commands()
    try:
        assert shell._STOPPING.is_set()
    finally:
        shell._end_stop()


def test_a_hurried_stop_is_named_too():
    shell.hurry_commands(0)


def test_so_is_one_a_signal_began():
    shell._begin_stop(by_a_signal=True)


@pytest.fixture
def stopping():
    yield
    shell.stop_commands()


def test_a_fixture_that_leaves_it_on_is_caught(stopping):
    pass


@pytest.fixture(scope="module")
def stopped_at_the_end():
    yield
    shell.stop_commands()


def test_a_module_scoped_fixture_is_caught_when_it_ends(stopped_at_the_end):
    assert not shell._STOPPING.is_set()
"""


def test_a_test_that_leaves_the_stop_on_fails_at_teardown(pytester):
    pytester.makepyfile(_SESSION)

    result = pytester.runpytest_inprocess(plugins=[conftest])

    result.assert_outcomes(passed=7, errors=5)
    result.stdout.fnmatch_lines([
        "*ERROR at teardown of test_a_stop_left_on_fails_the_test*",
        "*left the shell's stop on (boxman.utils.shell: _STOPPING).*"
        "End it in the test, in a finally: shell._end_stop().*",
        "*ERROR at teardown of test_a_hurried_stop_is_named_too*",
        "*(boxman.utils.shell: _STOPPING, _HURRY).*",
        "*ERROR at teardown of test_so_is_one_a_signal_began*",
        "*(boxman.utils.shell: _STOPPING, _stop_by_a_signal).*",
        "*ERROR at teardown of test_a_fixture_that_leaves_it_on_is_caught*",
        "*ERROR at teardown of test_a_module_scoped_fixture_is_caught_when_it_ends*",
    ])


def test_a_stop_begun_outside_a_test_fails_the_next_one_at_setup(pytester):
    pytester.makepyfile("""
from boxman.utils import shell

shell.stop_commands()       # as the module is imported


def test_the_first_test_is_told():
    pass


def test_the_one_after_it_is_not():
    assert not shell._STOPPING.is_set()
""")

    result = pytester.runpytest_inprocess(plugins=[conftest])

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines([
        "*ERROR at setup of test_the_first_test_is_told*",
        "*the shell's stop was on before this test began "
        "(boxman.utils.shell: _STOPPING), and no test left it*",
    ])


def test_it_is_said_beside_a_host_command_the_test_ran(pytester):
    """One failure says both."""
    pytester.makepyfile("""
import subprocess

from boxman.utils import shell


def test_it_does_both():
    subprocess.run(["virsh", "list", "--all"])
    shell.stop_commands()
""")

    result = pytester.runpytest_inprocess(plugins=[conftest])

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines([
        "*ERROR at teardown of test_it_does_both*",
        "*ran docker, virsh or sudo outside the integration tier*",
        "*    virsh list --all",
        "*left the shell's stop on (boxman.utils.shell: _STOPPING).*",
    ])
