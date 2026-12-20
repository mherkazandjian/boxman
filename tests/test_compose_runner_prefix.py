"""
The ``docker compose`` prefix every ``ComposeRunner`` command starts with.

It exists in two forms that must not drift: a string, for the commands run
through a shell, and an argv list, for ``exec`` (run without one). These
tests pin both for every shape of runner, and that they say the same thing.
"""

from __future__ import annotations

import shlex
from unittest.mock import MagicMock

import pytest

from boxman.providers.docker_compose.compose_runner import ComposeRunner
from fakes.shell_doubles import shell_answering

pytestmark = pytest.mark.unit

#: the runner's arguments, its prefix as argv and as a string
SHAPES = {
    "by-label": (
        {"project": "proj_stack"},
        ["env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "--env-file", "/dev/null", "-p", "proj_stack"],
        "env COMPOSE_PROJECT_NAME= docker compose --env-file /dev/null "
        "-p proj_stack"),
    "by-label-in-a-directory": (
        {"project": "p", "workdir": "/wd"},
        ["env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "--env-file", "/dev/null", "-p", "p", "--project-directory", "/wd"],
        "env COMPOSE_PROJECT_NAME= docker compose --env-file /dev/null "
        "-p p --project-directory /wd"),
    "file": (
        {"project": "proj_stack", "compose_file": "/wd/docker-compose.yml"},
        ["env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "-p", "proj_stack", "-f", "/wd/docker-compose.yml"],
        "env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
        "-f /wd/docker-compose.yml"),
    "file-and-directory-with-spaces": (
        {"project": "proj_stack", "compose_file": "/w d/docker-compose.yml",
         "workdir": "/w d"},
        ["env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "-p", "proj_stack", "-f", "/w d/docker-compose.yml",
         "--project-directory", "/w d"],
        "env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
        "-f '/w d/docker-compose.yml' --project-directory '/w d'"),
    "sudo-by-label": (
        {"project": "proj_stack", "use_sudo": True},
        ["sudo", "env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "--env-file", "/dev/null", "-p", "proj_stack"],
        "sudo env COMPOSE_PROJECT_NAME= docker compose --env-file /dev/null "
        "-p proj_stack"),
    "sudo-file-and-an-odd-project": (
        {"project": "my proj;x", "compose_file": "/w d/dc.yml",
         "workdir": "/w d", "use_sudo": True},
        ["sudo", "env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
         "-p", "my proj;x", "-f", "/w d/dc.yml", "--project-directory", "/w d"],
        "sudo env COMPOSE_PROJECT_NAME= docker compose -p 'my proj;x' "
        "-f '/w d/dc.yml' --project-directory '/w d'"),
}


@pytest.fixture(params=sorted(SHAPES))
def shape(request):
    kwargs, argv, base = SHAPES[request.param]
    return ComposeRunner(logger=MagicMock(), **kwargs), argv, base


class TestThePrefix:

    def test_as_an_argv_list(self, shape):
        runner, argv, _base = shape
        assert runner._base_argv() == argv

    def test_as_a_string(self, shape):
        runner, _argv, base = shape
        assert runner._base() == base
        assert runner._base_for() == base
        assert runner._base_for(None) == base
        assert runner._base_for("") == base

    def test_the_two_forms_say_the_same(self, shape):
        runner, _argv, _base = shape
        assert shlex.split(runner._base()) == runner._base_argv()
        assert shlex.join(runner._base_argv()) == runner._base()

    def test_exec_is_the_argv_form_and_what_follows(self, shape):
        runner, argv, _base = shape
        assert runner.exec_command("web") == argv + ["exec", "web", "sh"]
        assert runner.exec_command("web", ["ls", "-l"]) == argv + [
            "exec", "-T", "web", "ls", "-l"]

    @pytest.mark.parametrize("call, tail, kwargs", [
        (lambda r: r.down(), " down --remove-orphans", {"warn": True}),
        (lambda r: r.down_volumes(), " down --volumes --remove-orphans",
         {"warn": True}),
        (lambda r: r.stop(), " stop", {"warn": True}),
        (lambda r: r.ps_json(), " ps --all --format json",
         {"hide": True, "warn": True}),
    ], ids=["down", "down-volumes", "stop", "ps"])
    def test_a_command_is_the_string_form_and_what_follows(
            self, shape, call, tail, kwargs):
        runner, _argv, base = shape
        with shell_answering() as shell:
            call(runner)
        (ran,) = shell.calls
        assert ran.command == base + tail
        # as the runner was given it, and the default of boxman's own run()
        assert ran.kwargs == {**kwargs, "in_stream": False}


class TestThePrefixAgainstAnotherFile:
    """``_base_for(candidate)``: the same project, directory, pin and sudo,
    aimed at a file that is not the runner's own."""

    def test_it_replaces_the_runners_own_file(self):
        runner = ComposeRunner("proj_stack", "/wd/docker-compose.yml", "/wd",
                               logger=MagicMock(), use_sudo=True)
        assert runner._base_for("/wd/.cand idate") == (
            "sudo env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
            "-f '/wd/.cand idate' --project-directory /wd")
        # and the runner's own prefix is as it was
        assert runner._base() == (
            "sudo env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
            "-f /wd/docker-compose.yml --project-directory /wd")
        assert runner._base_argv() == [
            "sudo", "env", "COMPOSE_PROJECT_NAME=", "docker", "compose",
            "-p", "proj_stack", "-f", "/wd/docker-compose.yml",
            "--project-directory", "/wd"]

    def test_given_to_a_runner_by_label_it_is_used_as_the_file(self):
        runner = ComposeRunner("proj_stack", logger=MagicMock())
        # a file is named, so nothing has to keep `.env` from naming one
        assert runner._base_for("/wd/.candidate") == (
            "env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
            "-f /wd/.candidate")

    @pytest.mark.parametrize("call, tail", [
        (lambda r, f: r.validate(f), " config --quiet"),
        (lambda r, f: r.resolved_model(f), " config --format json"),
    ], ids=["validate", "resolved-model"])
    def test_validation_runs_against_the_candidate(self, call, tail):
        runner = ComposeRunner("proj_stack", "/wd/docker-compose.yml", "/wd",
                               logger=MagicMock())
        with shell_answering(stdout="{}") as shell:
            call(runner, "/wd/.candidate")
        assert shell.commands[-1] == (
            "env COMPOSE_PROJECT_NAME= docker compose -p proj_stack "
            "-f /wd/.candidate --project-directory /wd" + tail)
