"""
Where a shipped box gives its guests their network config.

cloud-init takes network config from its datasource alone. For a template
boxman builds, that is the ``cloudinit_network_config:`` key, which boxman
writes as the NoCloud ``network-config``. A ``network:`` in the ``cloudinit:``
user-data is ignored, and the template gets boxman's default: DHCP on every
NIC.

The three ``multi-cluster-routed-via-*`` boxes had their guests' static
transit addresses there, per MAC. app1 and app2 came up with no address on
the NICs towards the router, and nothing could cross it. Ten more boxes, the
tutorial's four configs and the test-runner VM's had a DHCP-only ``network:``
in user-data, which did nothing and said otherwise.
"""

from __future__ import annotations

import fnmatch
import glob
import ipaddress
import os

import pytest
import yaml
from tests import test_provision_boxes as boxes

from boxman.utils.jinja_env import create_jinja_env

pytestmark = pytest.mark.unit

#: every config under boxes/, the projects of a multi-project box included
CONFIGS = sorted(
    os.path.relpath(os.path.dirname(path), boxes.BOXES_DIR)
    for path in glob.glob(os.path.join(boxes.BOXES_DIR, "**", "conf.yml"),
                          recursive=True))

#: where the other configs with a template in them are: the tutorial's, and
#: the test-runner VM's
OTHER_CONFIGS = ("doc/tutorial/**/conf*.yml", "data/dev/test-runner/conf.yml")


def configs_elsewhere(root: str) -> list[str]:
    """The configs under *root* that OTHER_CONFIGS names, relative to it.

    Not the ``<config>.rendered.yml`` that boxman writes beside a config each
    time it loads one. git ignores those, so the repository does not ship
    them; and a copy written before its config changed would be held to
    what the config no longer says.
    """
    return sorted(
        os.path.relpath(path, root)
        for pattern in OTHER_CONFIGS
        for path in glob.glob(os.path.join(root, pattern), recursive=True)
        if not path.endswith(".rendered.yml"))


ELSEWHERE = configs_elsewhere(boxes.BOXMAN_DIR)

ROUTED = ["multi-cluster-routed-via-ceos", "multi-cluster-routed-via-frr",
          "multi-cluster-routed-via-srlinux"]


def network_in_user_data(config: dict) -> list[str]:
    """What is wrong in *config*, a line for each template whose user-data
    has a ``network:`` of its own."""
    wrong = []
    for key, template in (config.get("templates") or {}).items():
        user_data = template.get("cloudinit")
        if not isinstance(user_data, str):
            continue
        parsed = yaml.safe_load(user_data)
        if isinstance(parsed, dict) and "network" in parsed:
            wrong.append(
                f"templates.{key}.cloudinit has a top-level `network:`. "
                f"cloud-init does not take network config from user-data, "
                f"so it is ignored and the template gets boxman's default "
                f"(DHCP on every NIC). Give it under "
                f"templates.{key}.cloudinit_network_config instead, without "
                f"the `network:` line: `version: 2`, then `ethernets:`")
    return wrong


def applied(network_config: dict, nic: str, mac: str) -> str | None:
    """The block of *network_config* that a NIC called *nic*, with the MAC
    *mac*, is configured by, as netplan and systemd-networkd have it.

    netplan writes each block of ``ethernets:`` to a file of its own,
    ``10-netplan-<the block's name>.network``, and systemd-networkd applies
    the first file, in the order of their names, that matches the NIC: every
    later one is ignored, even if it matches as well.
    """
    for name in sorted(network_config["ethernets"]):
        match = network_config["ethernets"][name].get("match") or {}
        if "macaddress" in match:
            if match["macaddress"].lower() == mac.lower():
                return name
        elif fnmatch.fnmatchcase(nic, match.get("name", name)):
            return name
    return None


@pytest.fixture
def box(monkeypatch):
    """The config of a box boxman ships, as the box tests render it."""
    def parsed(name: str) -> dict:
        box_dir = os.path.join(boxes.BOXES_DIR, name)
        # parse_box_config() sets it when it is unset, and would leave it set
        monkeypatch.setenv("BOXMAN_CONF_DIR", box_dir)
        return boxes.parse_box_config(box_dir)
    return parsed


class TestEveryShippedBox:

    @pytest.mark.parametrize("name", CONFIGS)
    def test_no_templates_user_data_has_a_network_of_its_own(self, box, name):
        wrong = network_in_user_data(box(name))
        assert not wrong, f"boxes/{name}/conf.yml: " + "; ".join(wrong)

    def test_the_tutorial_and_the_runner_are_looked_at_too(self):
        assert "data/dev/test-runner/conf.yml" in ELSEWHERE
        assert len(ELSEWHERE) >= 5

    def test_but_not_the_copies_boxman_renders_beside_a_config(self, tmp_path):
        """Running a tutorial leaves a ``conf.rendered.yml`` there."""
        tutorial = tmp_path / "doc" / "tutorial" / "tutorial2"
        tutorial.mkdir(parents=True)
        for name in ("conf.yml", "conf.rendered.yml",
                     "conf-scaled.yml", "conf-scaled.rendered.yml"):
            (tutorial / name).write_text("templates: {}\n")
        assert configs_elsewhere(str(tmp_path)) == [
            "doc/tutorial/tutorial2/conf-scaled.yml",
            "doc/tutorial/tutorial2/conf.yml"]

    @pytest.mark.parametrize("path", ELSEWHERE)
    def test_nor_has_any_other_config_the_repository_ships(self, path):
        whole = os.path.join(boxes.BOXMAN_DIR, path)
        config = yaml.safe_load(
            create_jinja_env(os.path.dirname(whole))
            .get_template(os.path.basename(whole)).render())
        assert config["templates"]
        wrong = network_in_user_data(config)
        assert not wrong, f"{path}: " + "; ".join(wrong)

    @pytest.mark.parametrize("name", CONFIGS)
    def test_a_network_config_it_gives_is_one_cloud_init_reads(self, box, name):
        """Version 2, with ``ethernets:`` at the top: the NoCloud
        ``network-config`` as boxman's own default writes it."""
        for template in (box(name).get("templates") or {}).values():
            given = template.get("cloudinit_network_config")
            if given is None or str(given).strip().lower() == "disabled":
                continue
            parsed = yaml.safe_load(given)
            assert parsed["version"] == 2
            assert parsed["ethernets"]
            assert "network" not in parsed


class TestTheCheckItself:
    """On configs written here, so that it is known to find what it is for."""

    def test_a_network_in_user_data_is_found_with_the_key_to_use(self):
        config = {"templates": {"base": {"cloudinit": (
            "#cloud-config\nhostname: x\nnetwork:\n  version: 2\n"
            "  ethernets:\n    all:\n      dhcp4: true\n")}}}
        (wrong,) = network_in_user_data(config)
        assert wrong == (
            "templates.base.cloudinit has a top-level `network:`. cloud-init "
            "does not take network config from user-data, so it is ignored "
            "and the template gets boxman's default (DHCP on every NIC). "
            "Give it under templates.base.cloudinit_network_config instead, "
            "without the `network:` line: `version: 2`, then `ethernets:`")

    @pytest.mark.parametrize("template", [
        {"cloudinit": "#cloud-config\nhostname: x\n"},
        {"cloudinit": "#cloud-config\nwrite_files:\n  - path: /etc/x\n"
                      "    content: |\n      network:\n        version: 2\n"},
        {"cloudinit": None}, {},
        {"cloudinit": "#cloud-config\nhostname: x\n",
         "cloudinit_network_config": "version: 2\nethernets: {}\n"},
    ], ids=["none", "a-file-that-says-network", "no-user-data", "no-cloud-init",
            "under-its-own-key"])
    def test_any_other_template_is_left_alone(self, template):
        assert network_in_user_data({"templates": {"base": template}}) == []

    def test_each_template_is_named(self):
        bad = {"cloudinit": "network: {version: 2}\n"}
        good = {"cloudinit": "hostname: x\n"}
        wrong = network_in_user_data(
            {"templates": {"a": bad, "b": good, "c": bad}})
        assert [line.split()[0] for line in wrong] == [
            "templates.a.cloudinit", "templates.c.cloudinit"]


#: the four NICs of the routed boxes' two VMs, as the guests name them
NICS = {
    "cluster_1/app1": [("enp1s0", "52:54:00:11:01:01"),
                       ("enp7s0", "52:54:00:11:01:02")],
    "cluster_2/app2": [("enp1s0", "52:54:00:11:02:01"),
                       ("enp7s0", "52:54:00:11:02:02")],
}


@pytest.mark.parametrize("name", ROUTED)
class TestTheRoutedBoxes:
    """Two VMs, each with a NIC on its cluster's NAT network and one on the
    shared bridge towards the router, at a static address."""

    @pytest.fixture
    def template(self, box, name) -> dict:
        (template,) = box(name)["templates"].values()
        return template

    @pytest.fixture
    def network_config(self, template) -> dict:
        return yaml.safe_load(template["cloudinit_network_config"])

    def test_the_guests_network_config_is_under_its_own_key(
            self, template, network_config):
        assert "network" not in yaml.safe_load(template["cloudinit"])
        assert network_config["version"] == 2

    def test_every_nic_of_every_vm_has_a_block_of_its_own(
            self, box, name, network_config):
        macs = sorted(
            adapter["mac"]
            for _cluster, _vm, vm_cfg in boxes.iter_vms(box(name))
            for adapter in vm_cfg["network_adapters"])
        assert macs == sorted(mac for nics in NICS.values() for _nic, mac in nics)
        assert macs == sorted(
            block["match"]["macaddress"]
            for block in network_config["ethernets"].values()
            if "macaddress" in block.get("match", {}))

    @pytest.mark.parametrize("where, nic, block", [
        ("cluster_1/app1", 0, "mgmt-app1"), ("cluster_1/app1", 1, "transit-a"),
        ("cluster_2/app2", 0, "mgmt-app2"), ("cluster_2/app2", 1, "transit-b"),
    ])
    def test_a_vms_nic_is_configured_by_its_own_block_not_by_the_catch_all(
            self, network_config, where, nic, block):
        assert applied(network_config, *NICS[where][nic]) == block

    def test_the_transit_nics_have_their_addresses_and_a_route_to_the_other(
            self, network_config):
        blocks = network_config["ethernets"]
        assert blocks["transit-a"]["addresses"] == ["10.10.1.10/24"]
        assert blocks["transit-a"]["routes"] == [
            {"to": "10.10.2.0/24", "via": "10.10.1.1"}]
        assert blocks["transit-b"]["addresses"] == ["10.10.2.10/24"]
        assert blocks["transit-b"]["routes"] == [
            {"to": "10.10.1.0/24", "via": "10.10.2.1"}]
        for block in ("transit-a", "transit-b"):
            (address,) = blocks[block]["addresses"]
            (route,) = blocks[block]["routes"]
            assert ipaddress.ip_address(route["via"]) \
                in ipaddress.ip_interface(address).network

    @pytest.mark.parametrize("nic", ["enp1s0", "ens3", "eth0"])
    def test_the_template_vm_itself_still_gets_dhcp(self, network_config, nic):
        """It is none of the four: one NIC, with a MAC of its own. It
        installs packages, so it needs an address."""
        block = applied(network_config, nic, "52:54:00:aa:bb:cc")
        assert block is not None, "no block matches the template VM's NIC"
        assert network_config["ethernets"][block]["dhcp4"] is True
        assert "addresses" not in network_config["ethernets"][block]

    def test_the_catch_all_sorts_after_every_block_that_matches_a_mac(
            self, network_config):
        """``10-netplan-<name>.network``: the first that matches is applied.
        A catch-all named ``all-en`` would take app1's and app2's NICs."""
        by_mac = [name for name, block in network_config["ethernets"].items()
                  if "macaddress" in block.get("match", {})]
        by_name = [name for name, block in network_config["ethernets"].items()
                   if "name" in block.get("match", {})]
        assert by_mac and by_name
        assert max(by_mac) < min(by_name)

    def test_the_template_has_a_name_no_other_box_uses(self, box, name, template):
        """boxman reuses a template that is already there: under a shared
        name, the one another box built has that box's network config."""
        others = {
            other_template["name"]
            for other in CONFIGS if other != name
            for other_template in (box(other).get("templates") or {}).values()}
        assert template["name"] not in others
        assert {cluster["base_image"]
                for cluster in box(name)["clusters"].values()} == {
            template["name"]}


class TestWhichBlockANicGets:
    """``applied``, on network configs written here."""

    CONFIG = {"version": 2, "ethernets": {
        "mgmt-app1": {"match": {"macaddress": "52:54:00:11:01:01"},
                      "dhcp4": True},
        "zz-any-en": {"match": {"name": "en*"}, "dhcp4": True},
    }}

    def test_a_mac_block_wins_over_a_catch_all_that_sorts_after_it(self):
        assert applied(self.CONFIG, "enp1s0", "52:54:00:11:01:01") == "mgmt-app1"
        assert applied(self.CONFIG, "enp1s0", "52:54:00:aa:bb:cc") == "zz-any-en"
        assert applied(self.CONFIG, "eth0", "52:54:00:aa:bb:cc") is None

    def test_a_catch_all_that_sorts_first_takes_the_nic(self):
        """What boxman's default names its own: ``all-en``."""
        config = {"version": 2, "ethernets": {
            **self.CONFIG["ethernets"],
            "all-en": {"match": {"name": "en*"}, "dhcp4": True}}}
        assert applied(config, "enp1s0", "52:54:00:11:01:01") == "all-en"

    def test_a_block_with_no_match_is_the_nic_of_its_name(self):
        config = {"version": 2, "ethernets": {"eth0": {"dhcp4": True}}}
        assert applied(config, "eth0", "52:54:00:aa:bb:cc") == "eth0"
        assert applied(config, "eth1", "52:54:00:aa:bb:cc") is None


class TestTheFrrRouter:

    def test_its_address_lines_can_be_run_twice(self, box):
        """zebra installs the two addresses from frr.conf as well, and
        ``ip address add`` then failed: "Address already assigned"."""
        nodes = box("multi-cluster-routed-via-frr")[
            "containerlab"]["topology"]["nodes"]
        lines = [line for line in nodes["router"]["exec"] if "address" in line]
        assert lines == ["ip address replace 10.10.1.1/24 dev eth1",
                         "ip address replace 10.10.2.1/24 dev eth2"]
