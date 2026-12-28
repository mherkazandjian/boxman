"""
What the docker-compose session does at the places that repeat each other.

Four things are written more than once in the provider, and these tests pin
each copy on its own, so the copies can share code without one of them
changing:

* where a ``ComposeRunner`` is built (five places);
* how the output of ``docker compose ps --format json`` is read (two);
* the removal of a cluster, by ``down`` and by ``down --volumes`` (two);
* how the generator reads the networks a service is attached to (four).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import pytest

from boxman.exceptions import ConfigError, ProvisionError
from boxman.providers.docker_compose import session as session_module
from boxman.providers.docker_compose.compose_generator import (
    NET_PROVENANCE_KEY,
    ComposeGenerator,
)
from boxman.providers.docker_compose.session import (
    DockerComposeSession,
    _FileFirstRunner,
    _format_ports,
)
from conftest import project_context

pytestmark = pytest.mark.unit

CLUSTER = "stack"


def _ok(stdout: str | None = "") -> SimpleNamespace:
    return SimpleNamespace(ok=True, stdout=stdout, stderr="")


def _fail(stderr: str = "boom", stdout: str | None = "") -> SimpleNamespace:
    return SimpleNamespace(ok=False, stdout=stdout, stderr=stderr)


def _session(tmp_path: Path, use_sudo: bool = False) -> DockerComposeSession:
    session = DockerComposeSession({
        "project": "proj",
        "provider": {"docker-compose": {"use_sudo": use_sudo}}})
    session.project_context = project_context(
        "proj", config_path=str(tmp_path / "conf.yml"))
    session.logger = MagicMock()
    return session


class _Runner:
    """A runner that records what it was asked and answers from ``results``
    (``None``, the default, is what the session takes for success)."""

    def __init__(self, compose_file: str | None = "/wd/docker-compose.yml"):
        self.project = "the-project"
        self.compose_file = compose_file
        self.calls: list[str] = []
        self.results: dict = {}

    def _did(self, name: str):
        self.calls.append(name)
        return self.results.get(name)

    def down(self):
        return self._did("down")

    def down_volumes(self):
        return self._did("down_volumes")

    def stop(self):
        return self._did("stop")

    def ps_json(self):
        return self._did("ps_json")


def _logged(logger: MagicMock, level: str) -> list[str]:
    return [c.args[0] for c in getattr(logger, level).call_args_list]


# --------------------------------------------------------------------------
# where a runner is built
# --------------------------------------------------------------------------

class TestWhereARunnerIsBuilt:
    """Every runner gets the project, the session's logger and its sudo
    setting. The file and its directory go only to a runner that is to use
    the file: one built without them works by project label alone."""

    @pytest.fixture(params=[False, True], ids=["no-sudo", "sudo"])
    def session(self, request, tmp_path: Path) -> DockerComposeSession:
        return _session(tmp_path, use_sudo=request.param)

    @staticmethod
    def _building(built: list, make=lambda kwargs: SimpleNamespace(**kwargs)):
        def build(**kwargs):
            built.append(kwargs)
            return make(kwargs)
        return mock.patch.object(session_module, "ComposeRunner", side_effect=build)

    @staticmethod
    def _common(session) -> dict:
        return {"project": session._compose_project(CLUSTER),
                "logger": session.logger, "use_sudo": session.use_sudo}

    def test_a_teardown_with_no_file_builds_one_runner_by_label(
            self, session, tmp_path: Path):
        wd = tmp_path / "wd"
        built: list = []
        with self._building(built):
            runner, workdir, compose_file = session._teardown_runner(
                CLUSTER, {"workdir": str(wd)})
        assert built == [self._common(session)]
        assert vars(runner) == built[0]
        assert (workdir, compose_file) == (str(wd), str(wd / "docker-compose.yml"))

    def test_a_teardown_with_a_file_tries_it_first_and_the_label_second(
            self, session, tmp_path: Path):
        wd = tmp_path / "wd"
        wd.mkdir()
        (wd / "docker-compose.yml").write_text("services: {}\n")
        built: list = []
        with self._building(built):
            runner, workdir, compose_file = session._teardown_runner(
                CLUSTER, {"workdir": str(wd)})
        assert (workdir, compose_file) == (str(wd), str(wd / "docker-compose.yml"))
        common = self._common(session)
        assert built == [common,
                         {**common, "compose_file": compose_file, "workdir": str(wd)}]
        assert isinstance(runner, _FileFirstRunner)
        assert vars(runner._label_only) == built[0]
        assert vars(runner._primary) == built[1]
        assert (runner._cluster_name, runner._compose_file, runner._logger) == (
            CLUSTER, compose_file, session.logger)

    @pytest.mark.parametrize("stopped", [None, _ok(), _fail()],
                             ids=["no-result", "ok", "failed"])
    def test_the_stop_by_label_builds_one_runner_by_label(
            self, session, stopped):
        built: list = []
        stopper = _Runner(compose_file=None)
        stopper.results["stop"] = stopped
        with self._building(built, make=lambda kwargs: stopper):
            answer = session._stop_what_we_can(CLUSTER, {"workdir": "/nowhere"})
        assert answer is (stopped is None or stopped.ok)
        assert built == [self._common(session)]
        assert stopper.calls == ["stop"]
        assert _logged(session.logger, "info") == [
            f"[{CLUSTER}] docker compose stop (by project label)"]

    def test_a_bring_up_builds_its_runner_on_the_file_it_validated(self, session):
        built: list = []
        compose = {"services": {}}
        with mock.patch.object(session._generator, "generate", return_value=compose), \
             mock.patch.object(session, "_write_validated",
                               return_value="/wd/docker-compose.yml") as write, \
             self._building(built):
            runner, workdir, compose_file = session._compose_context(
                CLUSTER, {"workdir": "/wd"})
        assert (workdir, compose_file) == ("/wd", "/wd/docker-compose.yml")
        assert built == [{**self._common(session),
                          "compose_file": "/wd/docker-compose.yml", "workdir": "/wd"}]
        assert vars(runner) == built[0]
        write.assert_called_once_with(
            CLUSTER, compose, "/wd", session._compose_project(CLUSTER))

    def test_validation_builds_its_probe_on_the_file_to_be_published(
            self, session, tmp_path: Path):
        class StopHereError(Exception):
            """Raised by the probe's preflight, the first thing done with it."""

        def probe(_kwargs):
            made = MagicMock()
            made.preflight.side_effect = StopHereError
            return made

        wd = tmp_path / "wd"
        built: list = []
        with self._building(built, make=probe):
            with pytest.raises(StopHereError):
                session._write_validated(
                    CLUSTER, {"services": {}}, str(wd), "the-project")
        assert built == [{"project": "the-project",
                          "compose_file": str(wd / "docker-compose.yml"),
                          "workdir": str(wd), "logger": session.logger,
                          "use_sudo": session.use_sudo}]
        assert not wd.exists()


# --------------------------------------------------------------------------
# how `docker compose ps --format json` is read
# --------------------------------------------------------------------------

#: one object a line, as compose v2 prints; a line that is a JSON array, as
#: some builds print; padding, a blank line and a line that is not JSON
PS = "\n".join([
    '  {"Service": "web", "Name": "p-web-1", "State": "running",'
    ' "Health": "healthy", "Publishers": null}  ',
    '',
    'time="x" level=warning msg="not json"',
    '[{"Service": "db", "Name": "p-db-1", "State": "exited"},'
    ' {"Service": "cache", "Name": "p-cache-1"}]',
    '\t{"Service": "", "Name": "orphan"}',
    '{"Service": "nameless"}\r',
])


class TestHowPsIsRead:

    @staticmethod
    def _asked(tmp_path: Path, result):
        session = _session(tmp_path)
        runner = _Runner()
        runner.results["ps_json"] = result
        patched = mock.patch.object(
            session, "_teardown_runner",
            return_value=(runner, "/wd", "/wd/docker-compose.yml"))
        return session, runner, patched

    def test_the_status_has_a_row_for_every_object(self, tmp_path: Path):
        session, runner, patched = self._asked(tmp_path, _ok(PS))
        with patched:
            rows = session.container_status(CLUSTER, {})
        none = _format_ports(None)
        assert rows == [
            {"service": "web", "name": "p-web-1", "state": "running",
             "health": "healthy", "ports": none},
            {"service": "db", "name": "p-db-1", "state": "exited",
             "health": "", "ports": none},
            {"service": "cache", "name": "p-cache-1", "state": "",
             "health": "", "ports": none},
            {"service": "", "name": "orphan", "state": "", "health": "",
             "ports": none},
            {"service": "nameless", "name": "", "state": "", "health": "",
             "ports": none},
        ]
        assert runner.calls == ["ps_json"]

    def test_the_names_are_of_every_object_with_a_service_and_a_name(
            self, tmp_path: Path):
        session, runner, patched = self._asked(tmp_path, _ok(PS))
        with patched:
            names = session._container_names(CLUSTER, {})
        assert names == {"web": "p-web-1", "db": "p-db-1", "cache": "p-cache-1"}
        assert runner.calls == ["ps_json"]

    @pytest.mark.parametrize("stdout", [None, "", "\n\n", "not json\n"])
    def test_output_that_holds_no_object_is_nothing(self, tmp_path: Path, stdout):
        session, _runner, patched = self._asked(tmp_path, _ok(stdout))
        with patched:
            assert session.container_status(CLUSTER, {}) == []
            assert session._container_names(CLUSTER, {}) == {}

    def test_a_failed_ps_is_no_status_but_an_error_for_the_names(
            self, tmp_path: Path):
        result = _fail(stderr=" no such project \n", stdout=PS)
        session, _runner, patched = self._asked(tmp_path, result)
        with patched:
            assert session.container_status(CLUSTER, {}) == []
            with pytest.raises(ProvisionError) as raised:
                session._container_names(CLUSTER, {})
        assert str(raised.value) == (
            f"[{CLUSTER}] 'docker compose ps' failed — cannot determine "
            f"container names: no such project")
        assert _logged(session.logger, "warning") == []

    def test_a_failed_ps_that_says_nothing_still_names_the_failure(
            self, tmp_path: Path):
        session, _runner, patched = self._asked(tmp_path, _fail(stderr=""))
        with patched, pytest.raises(ProvisionError, match="no error output$"):
            session._container_names(CLUSTER, {})

    def test_a_cluster_that_cannot_be_asked_is_no_status_but_an_error_for_the_names(
            self, tmp_path: Path):
        session = _session(tmp_path)
        error = ConfigError("no 'workdir:'")
        with mock.patch.object(session, "_teardown_runner", side_effect=error):
            assert session.container_status(CLUSTER, {}) == []
            with pytest.raises(ConfigError) as raised:
                session._container_names(CLUSTER, {})
        assert raised.value is error
        assert _logged(session.logger, "warning") == [
            f"[{CLUSTER}] cannot query container status: no 'workdir:'"]


# --------------------------------------------------------------------------
# the removal of a cluster: `down`, and `down --volumes`
# --------------------------------------------------------------------------

#: why a failed removal is not retried by label, as both removals say it
NO_RETRY = (
    "boxman does not retry by project label, because compose's "
    "reconstruction from labels does not carry 'external: true' and would "
    "remove resources the configuration says to keep.")

#: what is said of the containers after a removal that ran and failed
LEFT_AS_COMPOSE_LEFT_THEM = (
    "Removal is incomplete -- it may already have removed some resources "
    "before failing. The containers were left as compose left them: boxman "
    "does not stop them by label here, because the failure may be a "
    "'pre_stop' hook and stopping anyway would perform the step compose "
    "withheld.")


class TestTheRemovalOfACluster:

    #: the session method, the runner method it runs, and what it calls it
    REMOVALS = {"down": ("down_cluster", "down", "down"),
                "destroy": ("destroy_cluster", "down_volumes", "down --volumes")}

    @pytest.fixture(params=sorted(REMOVALS))
    def removal(self, request):
        return (request.param, *self.REMOVALS[request.param])

    @staticmethod
    def _cluster(tmp_path: Path, runner: _Runner):
        """A session whose teardown runner is *runner*, over a compose file
        that exists."""
        session = _session(tmp_path)
        wd = tmp_path / "wd"
        wd.mkdir()
        compose_file = wd / "docker-compose.yml"
        compose_file.write_text("services: {}\n")
        patched = mock.patch.object(
            session, "_teardown_runner",
            return_value=(runner, str(wd), str(compose_file)))
        return session, compose_file, patched

    @pytest.mark.parametrize("answer", [None, _ok()], ids=["no-result", "ok"])
    def test_a_removal_that_works(self, tmp_path: Path, removal, answer):
        which, method, runs, verb = removal
        runner = _Runner()
        runner.results[runs] = answer
        session, compose_file, patched = self._cluster(tmp_path, runner)
        with patched, mock.patch.object(session_module, "ComposeRunner") as built:
            assert getattr(session, method)(CLUSTER, {}) is True
        assert runner.calls == [runs]
        built.assert_not_called()
        assert _logged(session.logger, "info") == [
            f"[{CLUSTER}] docker compose {verb}"]
        assert _logged(session.logger, "warning") == []
        assert _logged(session.logger, "error") == []
        # only the removal that also drops the volumes drops the file
        assert compose_file.exists() is (which == "down")

    def test_a_removal_that_runs_and_fails(self, tmp_path: Path, removal):
        which, method, runs, verb = removal
        runner = _Runner()
        runner.results[runs] = _fail(stderr="network proj_lan is in use\n")
        session, compose_file, patched = self._cluster(tmp_path, runner)
        with patched, mock.patch.object(session_module, "ComposeRunner") as built:
            assert getattr(session, method)(CLUSTER, {}) is False
        # it ran once, and nothing was stopped by label afterwards
        assert runner.calls == [runs]
        built.assert_not_called()
        assert _logged(session.logger, "info") == [
            f"[{CLUSTER}] docker compose {verb}"]
        assert _logged(session.logger, "error") == [
            f"[{CLUSTER}] incomplete teardown: 'docker compose {verb}' failed "
            f"using '{compose_file}'. {NO_RETRY} {LEFT_AS_COMPOSE_LEFT_THEM}"]
        reported = (f"[{CLUSTER}] 'docker compose {verb}' reported failure: "
                    f"network proj_lan is in use")
        kept = (f"[{CLUSTER}] keeping {compose_file} for retry "
                f"(teardown did not report success).")
        assert _logged(session.logger, "warning") == (
            [reported] if which == "down" else [reported, kept])
        assert compose_file.exists()

    @pytest.mark.parametrize("stopped, state", [
        (None, "the containers were stopped"),
        (_fail(), "the containers could NOT be stopped"),
    ], ids=["stopped", "not-stopped"])
    def test_a_removal_with_no_file_to_run_it_with(
            self, tmp_path: Path, removal, stopped, state):
        _which, method, _runs, _verb = removal
        # no file was found, so the teardown runner works by label alone
        runner = _Runner(compose_file=None)
        session, compose_file, patched = self._cluster(tmp_path, runner)
        stopper = _Runner(compose_file=None)
        stopper.results["stop"] = stopped
        why = DockerComposeSession._resource_removal_blocked(runner, str(compose_file))
        assert why and str(compose_file) in why
        with patched, mock.patch.object(
                session_module, "ComposeRunner", return_value=stopper) as built:
            assert getattr(session, method)(CLUSTER, {}) is False
        # nothing is removed by label; the containers are stopped by label
        assert runner.calls == []
        assert built.call_count == 1
        assert stopper.calls == ["stop"]
        assert _logged(session.logger, "info") == [
            f"[{CLUSTER}] docker compose stop (by project label)"]
        assert _logged(session.logger, "error") == [
            f"[{CLUSTER}] incomplete teardown: {why} Nothing was removed, "
            f"and {state}."]
        # the stop's own failure is the only warning: no file is "kept for
        # retry" by a removal that never ran
        assert _logged(session.logger, "warning") == (
            [] if stopped is None else
            [f"[{CLUSTER}] 'docker compose stop' reported failure: boom"])
        assert compose_file.exists()


# --------------------------------------------------------------------------
# how the generator reads the networks a service is attached to
# --------------------------------------------------------------------------

#: `networks:` of a service, written as a list and as a mapping
ATTACHED = {"list": ["lan", "other"],
            "mapping": {"lan": {"ipv4_address": "10.9.0.2"}, "other": None}}
NOT_ATTACHED = {"absent": {}, "none": {"networks": None},
                "empty-list": {"networks": []}, "empty-mapping": {"networks": {}},
                "elsewhere": {"networks": ["other"]},
                "elsewhere-mapping": {"networks": {"other": None}}}


class TestHowAServicesNetworksAreRead:

    @pytest.fixture
    def generator(self) -> ComposeGenerator:
        return ComposeGenerator(logger=MagicMock())

    @pytest.mark.parametrize("form", sorted(ATTACHED))
    def test_an_undefined_network_is_refused_in_either_form(self, generator, form):
        compose = {"services": {"web": {"networks": ATTACHED[form]}},
                   "networks": {"other": {}}}
        with pytest.raises(ConfigError, match="network 'lan' is not defined"):
            generator._assert_networks_resolve(CLUSTER, compose, {"web": {"lan"}})

    @pytest.mark.parametrize("service", sorted(NOT_ATTACHED))
    def test_an_undefined_network_nothing_attaches_to_is_let_be(
            self, generator, service):
        compose = {"services": {"web": NOT_ATTACHED[service]}, "networks": {}}
        generator._assert_networks_resolve(CLUSTER, compose, {"web": {"lan"}})

    @pytest.mark.parametrize("form", sorted(ATTACHED))
    def test_an_ambiguous_alias_is_refused_in_either_form(self, generator, form):
        compose = {"services": {"web": {"networks": ATTACHED[form]}}}
        with pytest.raises(ConfigError, match="bridge 'br-lan'"):
            generator._assert_no_ambiguous_alias(
                CLUSTER, compose, {"web": {"lan"}},
                {"lan": {}}, {"lan": {"bridge": "br-lan"}})

    @pytest.mark.parametrize("service", sorted(NOT_ATTACHED))
    def test_an_ambiguous_alias_nothing_attaches_to_is_let_be(
            self, generator, service):
        compose = {"services": {"web": NOT_ATTACHED[service]}}
        generator._assert_no_ambiguous_alias(
            CLUSTER, compose, {"web": {"lan"}},
            {"lan": {}}, {"lan": {"bridge": "br-lan"}})

    def test_the_networks_in_use_are_those_of_every_ungated_service(self):
        compose = {"services": {
            "a": {"networks": ["lan", "shared"]},
            "b": {"networks": {"mgmt": None, "lan": {"aliases": ["b"]}}},
            "c": {"networks": None},
            "d": {},
            "gated": {"profiles": ["debug"], "networks": ["only-debug"]},
            "gated-mapping": {"profiles": ["debug"], "networks": {"dbg2": None}},
            "damaged": "not a mapping",
        }}
        assert ComposeGenerator._effectively_attached(compose) == {
            "lan", "shared", "mgmt"}
        assert ComposeGenerator._effectively_attached({}) == set()
        assert ComposeGenerator._effectively_attached({"services": None}) == set()

    @pytest.mark.parametrize("form", sorted(ATTACHED))
    def test_provenance_keeps_the_references_still_attached_in_either_form(
            self, generator, form):
        compose = {"services": {"web": {"networks": ATTACHED[form]},
                                "db": {"networks": ATTACHED[form]},
                                "gone": {}}}
        generator._emit_net_provenance(
            compose,
            {"web": ["lan", "removed-by-override"], "db": ["dropped"],
             "gone": ["lan"]},
            {"lan": {}, "internal": {}}, {"lan": {"bridge": "br-lan"}})
        assert compose[NET_PROVENANCE_KEY] == {
            "native": {"web": ["lan"]}, "ambiguous": ["lan"]}

    @pytest.mark.parametrize("service", sorted(NOT_ATTACHED))
    def test_provenance_is_not_emitted_for_a_reference_nothing_attaches_to(
            self, generator, service):
        compose = {"services": {"web": NOT_ATTACHED[service]}}
        generator._emit_net_provenance(
            compose, {"web": ["lan"]}, {"lan": {}}, {"lan": {"bridge": "br-lan"}})
        assert NET_PROVENANCE_KEY not in compose
