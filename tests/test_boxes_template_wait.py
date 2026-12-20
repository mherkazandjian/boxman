"""
How long a shipped template's done marker is waited for.

A template with a ``cloudinit_done_marker`` is accepted only once boxman has
seen the marker, which it reads with the guest agent's ``guest-exec``.
Rocky/RHEL agents refuse ``guest-exec`` until they are restarted with
``BLOCK_RPCS=``, and these boxes restart them from ``runcmd``, after the
package step: the marker can be read only at the very end, and boxman polls
for it for ``cloudinit_done_timeout``. The 120s default is too short for a
package update on a first boot: on 2026-12-12 the Rocky 9 template's update
alone ran past five minutes, and boxman, which then waited blind, shut the
template down half-built and reported it created.
"""

from __future__ import annotations

import glob
import os

import pytest
import yaml
from tests import test_provision_boxes as boxes

pytestmark = pytest.mark.unit

#: every config under boxes/, the projects of a multi-project box included
CONFIGS = sorted(
    os.path.relpath(os.path.dirname(path), boxes.BOXES_DIR)
    for path in glob.glob(os.path.join(boxes.BOXES_DIR, "**", "conf.yml"),
                          recursive=True))

#: the shortest marker poll a template that allows guest-exec only from its
#: runcmd is given, in seconds
LATE_GUEST_EXEC_DONE_TIMEOUT = 900


def allows_guest_exec_late(template: dict) -> bool:
    """Whether *template*'s user-data allows ``guest-exec`` only from its
    ``runcmd``: it rewrites the agent's ``/etc/sysconfig/qemu-ga`` and
    restarts the agent there."""
    user_data = template.get("cloudinit")
    if not isinstance(user_data, str):
        return False
    parsed = yaml.safe_load(user_data) or {}
    rewrites = any(entry.get("path") == "/etc/sysconfig/qemu-ga"
                   for entry in parsed.get("write_files") or [])
    restarts = any("restart qemu-guest-agent" in str(command)
                   for command in parsed.get("runcmd") or [])
    return rewrites and restarts


@pytest.fixture
def templates(monkeypatch):
    """The templates of a box boxman ships, as the box tests render it."""
    def parsed(name: str) -> dict:
        box_dir = os.path.join(boxes.BOXES_DIR, name)
        # parse_box_config() sets it when it is unset, and would leave it set
        monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
        return boxes.parse_box_config(box_dir).get("templates") or {}
    return parsed


class TestATemplateThatAllowsGuestExecLate:

    def test_there_are_templates_to_check(self, templates):
        assert any(allows_guest_exec_late(template)
                   for name in CONFIGS
                   for template in templates(name).values())

    @pytest.mark.parametrize("name", CONFIGS)
    def test_its_done_marker_is_waited_for_long_enough(self, templates, name):
        wrong = []
        for key, template in templates(name).items():
            if not allows_guest_exec_late(template):
                continue
            timeout = int(template.get("cloudinit_done_timeout", 120))
            if not template.get("cloudinit_done_marker"):
                wrong.append(f"templates.{key} has no cloudinit_done_marker, "
                             f"so its cloud-init is never checked")
            elif timeout < LATE_GUEST_EXEC_DONE_TIMEOUT:
                wrong.append(
                    f"templates.{key} allows guest-exec only from its "
                    f"runcmd, after the package step, and waits {timeout}s "
                    f"for its done marker; set cloudinit_done_timeout to at "
                    f"least {LATE_GUEST_EXEC_DONE_TIMEOUT}")
        assert not wrong, f"{name}: " + "; ".join(wrong)
