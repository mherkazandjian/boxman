"""
The test-runner VM's disk, against what the integration tier puts on it.

``virt-clone`` refuses a clone whose disk would not fit the free space of its
pool if it were fully allocated, sparse as the qcow2 is. With a 60G disk the
runner's root had 35 GB free after a full tier, and the 40 GB clone of
``dc-provider-staging`` was refused: "requested volume capacity will exceed
the available pool space".
"""

from __future__ import annotations

import os
import re

import pytest
from tests import test_provision_boxes as boxes

pytestmark = pytest.mark.unit

RUNNER = os.path.join(os.path.dirname(boxes.BOXES_DIR),
                      "data", "dev", "test-runner")

#: What a full tier had taken of the runner's disk when it ended, in GB: a
#: 60G disk had 35 GB free. Container images (9.1), docker's build cache
#: (3.3), the templates (about 7), the system, and what the filesystem keeps
#: of the disk for itself.
A_FULL_TIER_TAKES = 60 - 35


def room_after_a_tier(disk: int) -> int:
    """About how many GB of a *disk* GB runner are free when a tier ends."""
    return disk - A_FULL_TIER_TAKES


def _gb(size) -> int:
    """``60G`` as 60."""
    held = re.fullmatch(r"(\d+)G", str(size))
    assert held, f"a disk size boxman's boxes do not write: {size!r}"
    return int(held.group(1))


def _template_disks(monkeypatch, box_dir: str) -> dict[str, int]:
    """``{template: its disk in GB}`` of the config in *box_dir*."""
    # parse_box_config() sets it when it is unset, and would leave it set
    monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
    config = boxes.parse_box_config(box_dir)
    return {f"{os.path.basename(box_dir)}/{key}": _gb(template["disk_size"])
            for key, template in (config.get("templates") or {}).items()}


@pytest.fixture
def runner_disk(monkeypatch) -> int:
    (disk,) = _template_disks(monkeypatch, RUNNER).values()
    return disk


@pytest.fixture
def largest_clone(monkeypatch) -> tuple[str, int]:
    """The largest disk a box of the tier clones, and the template it is."""
    disks: dict[str, int] = {}
    for box_dir in boxes.discover_boxes():
        disks.update(_template_disks(monkeypatch, box_dir))
    template = max(disks, key=disks.get)
    return template, disks[template]


def test_the_runner_has_room_for_the_largest_clone_at_the_end_of_a_tier(
        runner_disk, largest_clone):
    template, clone = largest_clone
    free = room_after_a_tier(runner_disk)
    assert free >= clone, (
        f"the runner's {runner_disk}G disk has about {free} GB free after a "
        f"full tier, and virt-clone refuses a clone of {template}, {clone} "
        f"GB: raise disk_size in data/dev/test-runner/conf.yml")


def test_the_disk_it_had_did_not_have_room_for_the_clone_that_was_refused():
    """60G, and the 40 GB clone of dc-provider-staging."""
    assert room_after_a_tier(60) < 40 <= room_after_a_tier(100)


def test_the_tier_has_a_clone_to_measure(largest_clone):
    template, clone = largest_clone
    assert clone >= 20, template


def test_the_readme_gives_the_size_the_config_has(runner_disk):
    with open(os.path.join(RUNNER, "README.md"), encoding="utf-8") as readme:
        text = readme.read()
    assert f"/ {runner_disk} GB system disk" in text
    assert "So does changing `disk_size`" in text
