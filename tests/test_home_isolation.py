"""
Which ``HOME`` a test runs under (``Homes`` in ``tests/conftest.py``).

Outside the integration tier, each test has an empty one of its own, set
before any of its fixtures is set up. In the integration tier a test keeps
the one it was started with, from the setup of its widest fixture to that
fixture's teardown: pytest sets class- and module-scoped fixtures up before
function-scoped ones, so a ``HOME`` that a function-scoped fixture set had
``provisioned_box`` of ``test_provision_boxes.py`` provision under one
``HOME`` and its tests look under another.

The integration tier itself needs docker and KVM. Its ordering is pinned
here with fixtures of the same scopes, marked as its are, in a session of
their own.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

import conftest

pytest_plugins = ["pytester"]

#: A session whose fixtures are scoped and marked as the integration tier's
#: are. PROCESS_HOME is the HOME the session runs under: taken when the file
#: is collected, before any test is set up.
_INTEGRATION = """
import os

import pytest

PROCESS_HOME = os.path.expanduser("~")


@pytest.fixture(scope="class")
def provisioned_box():
    # as in test_provision_boxes.py: provisions under ~, for a whole class
    home = os.path.expanduser("~")
    yield home
    assert os.path.expanduser("~") == home, "torn down under another HOME"


@pytest.fixture(scope="module")
def hybrid_up():
    # as in test_docker_compose_provider_e2e.py: for the classes of a module
    # that is not marked as a whole
    home = os.path.expanduser("~")
    yield home
    assert os.path.expanduser("~") == home, "torn down under another HOME"


@pytest.mark.integration
class TestProvisionBox:

    def test_the_body_sees_the_home_the_class_fixture_ran_under(
            self, provisioned_box):
        assert os.path.expanduser("~") == provisioned_box

    def test_and_so_does_the_next_test_of_the_class(self, provisioned_box):
        assert os.path.expanduser("~") == provisioned_box

    def test_it_is_the_home_the_session_was_started_with(
            self, provisioned_box):
        assert provisioned_box == PROCESS_HOME


@pytest.mark.integration
class TestHybridVmContainer:

    def test_the_body_sees_the_home_the_module_fixture_ran_under(
            self, hybrid_up):
        assert os.path.expanduser("~") == hybrid_up == PROCESS_HOME


@pytest.mark.integration
class TestAnotherClassOfTheModule:

    def test_it_sees_that_home_too(self, hybrid_up, provisioned_box):
        assert os.path.expanduser("~") == hybrid_up == provisioned_box


@pytest.mark.integration
def test_one_with_no_fixture_keeps_it_as_well():
    assert os.path.expanduser("~") == PROCESS_HOME
"""

#: A session of the default selection.
_DEFAULT = """
import os

import pytest

PROCESS_HOME = os.path.expanduser("~")
SEEN = []


def _home():
    home = os.path.expanduser("~")
    assert home != PROCESS_HOME
    assert os.environ["XDG_CONFIG_HOME"] == os.path.join(home, ".config")
    return home


def test_a_test_has_an_empty_home_of_its_own():
    home = _home()
    assert os.listdir(home) == []
    with open(os.path.join(home, "left-behind"), "w"):
        pass
    SEEN.append(home)


def test_the_next_one_has_another_and_it_is_empty():
    home = _home()
    assert home not in SEEN
    assert os.listdir(home) == []
    SEEN.append(home)


def test_one_that_sets_home_itself_keeps_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert os.path.expanduser("~") == str(tmp_path)


def test_and_the_one_after_it_has_a_fresh_one():
    assert _home() not in SEEN


@pytest.fixture
def of_the_test():
    home = os.path.expanduser("~")
    yield home
    assert os.path.expanduser("~") == home, "torn down under another HOME"


def test_a_fixture_is_torn_down_under_the_home_it_was_set_up_under(
        of_the_test):
    assert of_the_test == _home()


@pytest.fixture(scope="module")
def shared():
    yield os.path.expanduser("~")
    _home()     # torn down under a test's HOME too, not the real one


@pytest.fixture(scope="class")
def of_the_class():
    yield os.path.expanduser("~")
    _home()


def test_a_module_fixture_is_set_up_under_the_home_of_its_first_test(shared):
    assert shared == _home()


def test_which_is_not_the_home_of_the_next_test_to_use_it(shared):
    assert shared != PROCESS_HOME
    assert shared != _home()


class TestAClass:

    def test_a_class_fixture_is_set_up_under_a_home_that_is_not_real(
            self, of_the_class):
        assert of_the_class == _home()

    def test_nor_is_it_real_for_the_next_test(self, of_the_class):
        assert of_the_class != PROCESS_HOME
"""


#: A session that runs both tiers, in the order of the file.
_MIXED = """
import os

import pytest

PROCESS_HOME = os.path.expanduser("~")


def test_a_default_test_first():
    assert os.path.expanduser("~") != PROCESS_HOME


@pytest.mark.integration
def test_an_integration_test_after_it_is_back_under_the_sessions_home():
    assert os.path.expanduser("~") == PROCESS_HOME
    assert os.environ.get("XDG_CONFIG_HOME") == {xdg!r}


def test_and_a_default_test_after_that_has_its_own_again():
    assert os.path.expanduser("~") != PROCESS_HOME
"""


@pytest.fixture
def session(pytester, private_tempdir):
    """Run a file of tests in a session of its own, under this suite's
    ``conftest``; returns the result and the ``HOME`` it ran under."""
    def run(source: str):
        pytester.makeini("[pytest]\nmarkers = integration: the real tools\n")
        pytester.makepyfile(source)
        before = dict(os.environ)
        result = pytester.runpytest_inprocess("-p", "no:randomly",
                                              plugins=[conftest])
        # the session put back what it replaced, and removed its homes
        assert {name: os.environ.get(name) for name in conftest.Homes.NAMES
                } == {name: before.get(name) for name in conftest.Homes.NAMES}
        assert list(Path(tempfile.gettempdir()).glob("boxman-tests-home-*")
                    ) == []
        return result
    return run


@pytest.fixture(scope="class")
def home_of_a_class_fixture():
    return os.path.expanduser("~")


class TestTheIntegrationTier:

    def test_a_test_sees_one_home_from_its_widest_fixture_to_its_body(
            self, session):
        """The class-scoped and the module-scoped fixture, their tests'
        bodies and the fixtures' teardowns all see the HOME the session
        was started with."""
        result = session(_INTEGRATION)
        result.assert_outcomes(passed=6)


    def test_it_is_put_back_between_a_default_test_and_an_integration_one(
            self, session):
        result = session(_MIXED.format(xdg=os.environ.get("XDG_CONFIG_HOME")))
        result.assert_outcomes(passed=3)


class TestTheDefaultSelection:

    def test_every_test_has_a_home_of_its_own_that_is_never_the_real_one(
            self, session):
        """And so has each of its fixtures, wider than a test or not, when
        it is set up and when it is torn down."""
        result = session(_DEFAULT)
        result.assert_outcomes(passed=9)

    def test_this_test_has_one(self, request):
        homes = request.config.stash[conftest._HOMES]
        home = Path(os.path.expanduser("~"))
        assert home.parent == homes.root
        assert list(home.iterdir()) == []
        assert os.environ["XDG_CONFIG_HOME"] == str(home / ".config")

    def test_a_class_scoped_fixture_of_this_suite_gets_one_too(
            self, request, home_of_a_class_fixture):
        """Set up before any function-scoped fixture, and still not under
        the HOME the suite was started with."""
        homes = request.config.stash[conftest._HOMES]
        assert Path(home_of_a_class_fixture).parent == homes.root


class TestHomes:

    def test_enter_gives_an_empty_home_and_leave_puts_everything_back(
            self, monkeypatch, private_tempdir):
        monkeypatch.setenv("HOME", "/home/someone")
        monkeypatch.setenv("XDG_CONFIG_HOME", "/home/someone/.cfg")
        monkeypatch.delenv("PYTHONUSERBASE", raising=False)
        homes = conftest.Homes()

        first = homes.enter()
        assert (os.environ["HOME"], os.environ["XDG_CONFIG_HOME"]) == (
            str(first), str(first / ".config"))
        assert list(first.iterdir()) == []
        homes.leave()
        assert (os.environ["HOME"], os.environ["XDG_CONFIG_HOME"]) == (
            "/home/someone", "/home/someone/.cfg")
        assert ("PYTHONUSERBASE" in os.environ) is False

        second = homes.enter()
        assert second != first and second.parent == first.parent == homes.root
        homes.leave()
        homes.leave()   # nothing to put back: nothing happens
        assert os.environ["HOME"] == "/home/someone"

    def test_entering_twice_keeps_what_was_there_before_the_first(
            self, monkeypatch, private_tempdir):
        """A session aborted mid-test leaves one entered."""
        monkeypatch.setenv("HOME", "/home/someone")
        homes = conftest.Homes()
        homes.enter()
        homes.enter()
        homes.leave()
        assert os.environ["HOME"] == "/home/someone"

    def test_a_python_a_test_starts_finds_the_packages_this_one_does(
            self, monkeypatch, private_tempdir):
        monkeypatch.delenv("PYTHONUSERBASE", raising=False)
        monkeypatch.setattr(conftest, "_USER_BASE", "/home/someone/.local")
        homes = conftest.Homes()
        homes.enter()
        assert os.environ["PYTHONUSERBASE"] == "/home/someone/.local"
        homes.leave()
        assert "PYTHONUSERBASE" not in os.environ

        monkeypatch.setenv("PYTHONUSERBASE", "/opt/userbase")
        homes.enter()
        assert os.environ["PYTHONUSERBASE"] == "/opt/userbase"
        homes.leave()
        assert os.environ["PYTHONUSERBASE"] == "/opt/userbase"
