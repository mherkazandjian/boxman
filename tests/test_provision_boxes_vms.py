"""
Which VMs the box tests check (``tests/test_provision_boxes.py``), with no
hypervisor: the listing over the boxes boxman ships, and what a VM test does
on a box that declares no VM.

The box tests read only ``clusters.<c>.vms``. A version-2.0 config declares
its units under ``boxes:``, so every VM test of such a box walked no VM and
passed.
"""

from __future__ import annotations

import copy
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from tests import test_provision_boxes as boxes
from tests.conftest import make_bare_manager

#: every box under boxes/, not only those the tier provisions
ALL_BOXES = sorted(
    os.path.basename(os.path.dirname(path))
    for path in boxes.glob.glob(os.path.join(boxes.BOXES_DIR, "*/conf.yml")))

#: the tests of the class that check a VM: all but the one for what a lab
#: box is for, which goes by a table of its own (test_provision_boxes_lab.py)
VM_TESTS = sorted(name for name in vars(boxes.TestProvisionBox)
                  if name.startswith("test_")
                  and name != "test_the_lab_does_what_its_box_says")


@pytest.fixture
def box(monkeypatch):
    """The config of a box boxman ships, as the box tests parse it."""
    def parsed(name: str) -> dict:
        box_dir = os.path.join(boxes.BOXES_DIR, name)
        # parse_box_config() sets it when it is unset, and would leave it set
        monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
        return boxes.parse_box_config(box_dir)
    return parsed


def _listed(config: dict) -> list[tuple[str, str]]:
    return [(cluster, vm) for cluster, vm, _cfg in boxes.iter_vms(config)]


class TestTheVMsOfABox:

    def test_a_version_1_box_lists_the_vms_of_each_cluster(self, box):
        config = box("tiny-multi-cluster-ubuntu-24.04-cloudinit")
        assert str(config.get("version", "1.0")) == "1.0"
        assert _listed(config) == [("cluster_1", "vm1"), ("cluster_2", "vm1")]

    def test_a_version_2_hybrid_box_lists_the_libvirt_clusters_boxes(self, box):
        """``compute`` is libvirt, and node01 is under its ``boxes:``;
        ``services`` is docker-compose, and its ``web`` is a container."""
        config = box("hybrid-libvirt-docker-compose")
        assert str(config["version"]) == "2.0"
        assert _listed(config) == [("compute", "node01")]
        (_cluster, _name, node01), = boxes.iter_vms(config)
        assert node01 is config["clusters"]["compute"]["boxes"]["node01"]

    def test_a_version_2_box_of_containers_lists_none(self, box):
        config = box("docker-compose-standalone")
        assert sorted(config["clusters"]["web"]["boxes"]) == ["cache", "frontend"]
        assert _listed(config) == []

    @pytest.mark.parametrize("name", ALL_BOXES)
    def test_they_are_the_vms_boxman_reads_from_it(self, box, name):
        """boxman moves a libvirt cluster's ``boxes:`` to ``vms:`` when it
        loads a version-2.0 config, and leaves a docker-compose cluster's:
        after that, a VM is what is under ``vms:``."""
        config = box(name)
        loaded = make_bare_manager()._apply_config_version(copy.deepcopy(config))
        assert _listed(config) == [
            (cluster_name, vm_name)
            for cluster_name, cluster in loaded["clusters"].items()
            for vm_name in cluster.get("vms") or {}]

    @pytest.mark.parametrize("version", ["2.0", 2.0, 2])
    def test_a_version_2_cluster_takes_the_projects_provider(self, version):
        """With no ``provider:`` of its own, it has the project's first."""
        config = {"version": version, "provider": {"libvirt": {}},
                  "clusters": {"c1": {"boxes": {"vm01": {}}}}}
        assert _listed(config) == [("c1", "vm01")]
        config["provider"] = {"docker-compose": {}, "libvirt": {}}
        assert _listed(config) == []

    def test_vms_is_still_read_under_version_2(self):
        config = {"version": "2.0", "provider": {"libvirt": {}},
                  "clusters": {"c1": {"vms": {"vm01": {}}}}}
        assert _listed(config) == [("c1", "vm01")]

    @pytest.mark.parametrize("version", [None, "1.0", 1.0, 1])
    def test_boxes_are_not_read_under_version_1(self, version):
        """boxman ignores them there, and says so."""
        config = {"clusters": {"c1": {"boxes": {"vm01": {}},
                                      "vms": {"vm02": {}}}}}
        if version is not None:
            config["version"] = version
        assert _listed(config) == [("c1", "vm02")]

    @pytest.mark.parametrize("config", [
        {}, {"clusters": None}, {"clusters": {"c1": {"vms": None}}},
        {"version": "2.0", "clusters": {"c1": {"boxes": None}}},
    ], ids=["no-clusters", "empty-clusters", "empty-vms", "empty-boxes"])
    def test_a_block_left_empty_lists_none(self, config):
        assert _listed(config) == []


def _no_ssh(*_args, **_kwargs):
    raise AssertionError("a guest was asked something")


class TestAVMTestOnABoxWithNoVM:
    """It skips, saying why: walking no VM, it would pass on nothing."""

    def test_the_reason_names_each_cluster_with_its_provider(self, box):
        with pytest.raises(pytest.skip.Exception) as skipped:
            boxes.vms_or_skip(box("docker-compose-standalone"))
        assert str(skipped.value) == (
            "this box declares no VM; its clusters: web (docker-compose)")

    @pytest.mark.parametrize("name", VM_TESTS)
    def test_every_vm_test_skips(self, box, name):
        config = box("docker-compose-standalone")
        with patch.object(boxes, "ssh_cmd", side_effect=_no_ssh), \
             patch.object(boxes, "_run", side_effect=_no_ssh), \
             pytest.raises(pytest.skip.Exception, match="declares no VM"):
            getattr(boxes.TestProvisionBox(), name)(config)

    def test_a_box_with_a_vm_hands_them_all_on(self, box):
        config = box("rocky9-two-vms-cloudinit")
        assert [(cluster, vm) for cluster, vm, _cfg in boxes.vms_or_skip(config)] \
            == [("cluster_1", "node01"), ("cluster_1", "node02")]


class TestAVMTestOnTheHybridBox:
    """Its VM is asked now, where no guest was before."""

    def _nproc(self, config, answer: str) -> list[str]:
        asked = []

        def ssh(_ssh_config, host, command):
            asked.append(f"{host}: {command}")
            return SimpleNamespace(stdout=answer)

        with patch.object(boxes, "ssh_cmd", side_effect=ssh):
            try:
                boxes.TestProvisionBox().test_cpu(config)
            except pytest.skip.Exception as skipped:
                # a skip in there must not skip the test in here
                raise AssertionError(f"no VM was asked: {skipped}") from None
        return asked

    def test_the_vm_of_the_libvirt_cluster_is_asked(self, box):
        config = box("hybrid-libvirt-docker-compose")
        assert self._nproc(config, "2\n") == ["compute_node01: nproc"]

    def test_what_it_answers_can_fail_the_test(self, box):
        config = box("hybrid-libvirt-docker-compose")
        with pytest.raises(AssertionError,
                           match="Expected 2 vCPUs on compute_node01, got 1"):
            self._nproc(config, "1\n")
