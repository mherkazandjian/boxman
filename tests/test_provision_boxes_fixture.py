"""
The box tests' fixture (``provisioned`` in ``tests/test_provision_boxes.py``),
with boxman stood in for: what it runs, in which order, and what it says when
a step fails.

A step that failed used to end the fixture before its teardown, so a box
that failed half-built kept its VM and its networks, and the boxes after it
were refused for them. And its message was the step's stderr alone, which is
empty when boxman says why on stdout.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from tests import test_provision_boxes as boxes

BOX = os.path.join(boxes.BOXES_DIR, "tiny-libvirt-ubuntu-24.04-cloudinit")
SETUP = ["create-templates --force", "provision --force"]


def _answer(code: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(ok=code == 0, return_code=code, stdout=stdout,
                           stderr=stderr)


class _Boxman:
    """In place of ``_run``: each sub-command's answer, and what was run."""

    def __init__(self, **answers):
        self.answers = answers
        self.ran: list[str] = []

    def __call__(self, command, warn=False):
        words = command.split()
        assert words[:3] == ["boxman", "--conf", os.path.join(BOX, "conf.yml")]
        assert warn, "a step that fails must come back, not raise"
        self.ran.append(" ".join(words[3:]))
        return self.answers.get(words[3].replace("-", "_"), _answer())


@pytest.fixture(autouse=True)
def _the_boxes_own_directory(monkeypatch):
    # parse_box_config() sets it when it is unset, and would leave it set
    monkeypatch.setenv("BOXMAN_CONF_DIR", BOX)


def _failure(**answers) -> tuple[list[str], str]:
    """What was run, and the failure's message, when a step fails."""
    boxman = _Boxman(**answers)
    # no mirror is asked whether the box's images are still there
    with patch.object(boxes, "_run", boxman), \
         patch.object(boxes.image_checker, "check_refs", return_value=[]), \
         pytest.raises(pytest.fail.Exception) as failed:
        next(boxes.provisioned(BOX))
    return boxman.ran, str(failed.value)


class TestABoxThatProvisions:

    def test_is_deprovisioned_once_its_tests_are_over(self):
        boxman = _Boxman()
        with patch.object(boxes, "_run", boxman), \
             patch.object(boxes.image_checker, "check_refs", return_value=[]):
            body = boxes.provisioned(BOX)
            config = next(body)
            assert boxman.ran == SETUP
            assert next(body, None) is None      # the teardown
        assert boxman.ran == [*SETUP, "deprovision"]
        assert list(config["clusters"]) == ["cluster_1"]


class TestAStepThatFails:

    def test_a_failed_provision_is_deprovisioned_before_it_fails(self):
        ran, _message = _failure(provision=_answer(2))
        assert ran == [*SETUP, "deprovision"]

    def test_a_failed_create_templates_goes_no_further_and_cleans_up(self):
        ran, _message = _failure(create_templates=_answer(2))
        assert ran == ["create-templates --force", "deprovision"]

    def test_it_says_what_boxman_printed_on_stdout_and_stderr(self):
        """boxman logs its errors to stdout: the OCI box's failure read
        ``create-templates failed for …:`` with nothing after it."""
        _ran, message = _failure(create_templates=_answer(
            2, stdout="resolving the base image\nERROR: oras: not found\n"))
        assert message == (
            "create-templates failed for tiny-libvirt-ubuntu-24.04-cloudinit "
            "(exit 2)\n"
            "--- stdout, all of it ---\n"
            "resolving the base image\nERROR: oras: not found\n"
            "--- stderr ---\n(nothing)")

    def test_of_a_long_stdout_it_keeps_the_end(self):
        lines = "".join(f"line {n}\n" for n in range(1, 101))
        _ran, message = _failure(provision=_answer(
            1, stdout=lines, stderr="Traceback (most recent call last):\n"))
        shown = message.split("--- stdout, the last 40 of 100 lines ---\n")[1]
        assert shown.split("\n--- stderr ---\n") == [
            "\n".join(f"line {n}" for n in range(61, 101)),
            "Traceback (most recent call last):"]

    def test_colours_are_taken_out(self):
        _ran, message = _failure(provision=_answer(
            2, stdout="\x1b[31m\x1b[1mERROR\x1b[0m: no such network\n"))
        assert "\nERROR: no such network\n" in message
        assert "\x1b" not in message

    def test_a_cleanup_that_fails_after_provision_is_said_too(self):
        _ran, message = _failure(
            provision=_answer(2, stdout="ERROR: lab deploy failed\n"),
            deprovision=_answer(2, stdout="ERROR: network nat1 is still defined\n"))
        first, second = message.split("\n\nand the deprovision after it ")
        assert first.startswith("provision failed for ")
        assert second.startswith(
            "failed too (exit 2): what it built may still be there, in the "
            "way of the boxes after it\n")
        assert "ERROR: network nat1 is still defined" in second

    def test_after_create_templates_a_failed_cleanup_says_nothing(self):
        """Nothing of the box was built yet."""
        _ran, message = _failure(create_templates=_answer(2),
                                 deprovision=_answer(2))
        assert "deprovision" not in message
