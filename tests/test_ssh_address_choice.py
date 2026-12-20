"""
Which of a VM's addresses boxman reaches it at.

A VM's addresses were read as "whatever the first of ``lease``, ``arp`` and
the guest agent reports", and its ssh address as the first of those. A NIC
with a fixed address is up at boot, before the management NIC's DHCP lease
exists: for that moment ``lease`` is empty and the agent reports the fixed
address alone. The wait for addresses ended there, the ssh config got that
address and ``ssh-copy-id`` retried it for forty minutes: the static transit
address of a routed box's VM, on a bridge the host has no address on.

A VM with a NIC on a network boxman runs DHCP on is reached through that
NIC, and only that NIC's address counts. It is found by MAC, so a fixed
address on that network, which only the agent reports, is found too. Any
other VM is reached as before.

The session here is the real one, with ``virsh`` answered by the fake shell.
"""

from __future__ import annotations

import pytest
from tests.conftest import make_bare_manager

from boxman.providers.libvirt.session import LibVirtSession
from boxman.providers.libvirt.virsh_parse import DomifaddrRow, parse_domifaddr
from boxman.runtime import create_runtime

pytestmark = pytest.mark.unit

MGMT = "bprj__demo__bprj__clstr__cluster_1__clstr__mgmt"
DATA = "bprj__demo__bprj__clstr__cluster_1__clstr__data"
APP1 = "bprj__demo__bprj_cluster_1_app1"
APP2 = "bprj__demo__bprj_cluster_1_app2"

MGMT_MAC, TRANSIT_MAC = "52:54:00:11:01:01", "52:54:00:11:01:02"
MGMT_ADDRESS, TRANSIT_ADDRESS = "192.168.10.50", "10.10.1.10"

HEAD = (" Name       MAC address          Protocol     Address\n"
        "-------------------------------------------------------------\n")
NOTHING = HEAD


def table(*rows: tuple[str, str, str, str]) -> str:
    """``virsh domifaddr`` output with these rows."""
    return HEAD + "".join(
        f" {name:<10} {mac:<20} {protocol:<12} {address}\n"
        for name, mac, protocol, address in rows)


def domiflist(*rows: tuple[str, str, str, str]) -> str:
    """``virsh domiflist`` output: interface, type, source, MAC of each."""
    return (" Interface   Type      Source     Model    MAC\n"
            "-------------------------------------------------------\n"
            + "".join(f" {iface}  {kind}  {source}  virtio  {mac}\n"
                      for iface, kind, source, mac in rows))


#: app1 of a routed box: the management NIC, then the transit NIC
TWO_NICS = domiflist(("vnet3", "network", MGMT, MGMT_MAC),
                     ("vnet4", "bridge", "bx_inter_a", TRANSIT_MAC))
MGMT_LEASE = table(("vnet3", MGMT_MAC, "ipv4", f"{MGMT_ADDRESS}/24"))
#: what the guest agent reports before the management NIC has its lease
ONLY_TRANSIT = table(
    ("lo", "00:00:00:00:00:00", "ipv4", "127.0.0.1/8"),
    ("-", "-", "ipv6", "::1/128"),
    ("enp7s0", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
    ("-", "-", "ipv6", "fe80::5054:ff:fe11:102/64"),
    ("enp1s0", MGMT_MAC, "ipv6", "fe80::5054:ff:fe11:101/64"))


def network(dhcp=True, **more) -> dict:
    ip = {"address": "192.168.10.1", "netmask": "255.255.255.0"}
    if dhcp:
        ip["dhcp"] = {"range": {"start": "192.168.10.2",
                                "end": "192.168.10.254"}}
    return {"mode": "nat", "ip": ip, **more}


def adapter(source: str, mac: str | None = None, **more) -> dict:
    return {"network_source": source, **({"mac": mac} if mac else {}), **more}


ROUTED = [adapter("mgmt", MGMT_MAC), adapter("bx_inter_a", TRANSIT_MAC)]


class Lab:
    """A bare manager for one VM, ``app1``, over the real libvirt session."""

    def __init__(self, tmp_path, fake_shell, adapters=ROUTED, networks=None,
                 more_vms=()):
        self.shell = fake_shell
        self.states = {APP1: "running"}
        self.config = {
            "project": "demo",
            "workspace": {"path": str(tmp_path)},
            "shared_networks": {"bx_inter_a": {"bridge": "bx_inter_a"}},
            "clusters": {"cluster_1": {
                "workdir": str(tmp_path / "c1"),
                "admin_user": "admin",
                "admin_pass": "secret",
                "admin_key_name": "id_ed25519_boxman",
                "ssh_config": "ssh_config",
                "networks": ({"mgmt": network()} if networks is None
                             else networks),
                "vms": {"app1": {"hostname": "app1",
                                 "network_adapters": adapters},
                        **{vm: {"hostname": vm} for vm in more_vms}},
            }},
        }
        self.mgr = make_bare_manager(
            self.config, LibVirtSession(config={"provider": {"libvirt": {}}}))
        self.mgr.app_config = None
        self.mgr._runtime_name = "local"
        self.mgr._runtime_instance = create_runtime("local")
        self.mgr._docker_ssh_jump_stanza = lambda: None
        # the state query is not what this is about
        self.mgr._get_vm_states = lambda: dict(self.states)
        self.ssh_config = tmp_path / "ssh_config"
        (tmp_path / "id_ed25519_boxman").write_text("private\n")
        (tmp_path / "id_ed25519_boxman.pub").write_text("ssh-ed25519 AAAA t\n")
        fake_shell.on("virsh", "domstate", stdout="running\n")
        fake_shell.on("virsh", "domiflist", stdout=TWO_NICS)
        self.says(lease=NOTHING, arp=NOTHING, agent=NOTHING)

    def says(self, **sources: str) -> None:
        """What ``domifaddr`` prints for each source from now on."""
        for source, printed in sources.items():
            self.shell.on("virsh", "domifaddr", f"--source={source}",
                          stdout=printed)

    @property
    def address(self) -> str | None:
        cluster = self.config["clusters"]["cluster_1"]
        return self.mgr.vm_ssh_address("cluster_1", cluster["vms"]["app1"], APP1)

    def asked(self, word: str) -> int:
        return len(self.shell.runs("virsh", word))

    def warned(self) -> list[str]:
        return [call.args[0]
                for call in self.mgr.logger.warning.call_args_list if call.args]


@pytest.fixture
def lab(tmp_path, fake_shell) -> Lab:
    return Lab(tmp_path, fake_shell)


class TestAFixedAddressOnAnotherNicComesUpFirst:
    """The race: the transit NIC's fixed address is all there is, and then
    the management NIC gets its lease."""

    @pytest.fixture
    def rounds(self, lab, monkeypatch) -> list[float]:
        """The wait's sleeps. The lease is there after the second."""
        slept: list[float] = []

        def sleep(seconds):
            slept.append(seconds)
            if len(slept) == 2:
                lab.says(lease=MGMT_LEASE)
        monkeypatch.setattr("boxman.manager_parts.networks.time.sleep", sleep)
        lab.says(agent=ONLY_TRANSIT)
        return slept

    def test_the_transit_address_alone_is_not_the_vms_address(self, lab):
        lab.says(agent=ONLY_TRANSIT)
        assert lab.mgr.provider.get_vm_ip_addresses(APP1) == {
            "enp7s0": TRANSIT_ADDRESS}
        assert lab.address is None

    def test_the_wait_goes_on_until_the_management_lease(self, lab, rounds):
        assert lab.mgr.wait_for_vm_ips([APP1]) is True
        assert rounds == [1, 2]
        assert lab.address == MGMT_ADDRESS

    def test_the_wait_gives_up_when_it_never_comes(self, lab, monkeypatch):
        lab.says(agent=ONLY_TRANSIT)
        monkeypatch.setattr("boxman.manager_parts.networks.time.sleep",
                            lambda seconds: None)
        assert lab.mgr.wait_for_vm_ips([APP1], max_wait=30) is False
        assert "not every VM had an IP address after 30s" in lab.warned()[-1]

    def test_the_ssh_config_and_the_key_go_to_the_management_address(
            self, lab, rounds, fake_shell):
        fake_shell.on("sshpass", "ssh-copy-id")
        fake_shell.on("ssh", "hostname", stdout="app1\n")
        lab.mgr.wait_for_vm_ips([APP1])
        lab.mgr.setup_ssh_access()
        written = lab.ssh_config.read_text()
        assert f"Hostname {MGMT_ADDRESS}\n" in written
        assert TRANSIT_ADDRESS not in written
        copied = fake_shell.ran("sshpass", "ssh-copy-id")
        assert copied.argv[-1] == f"admin@{MGMT_ADDRESS}"

    def test_a_config_written_in_that_moment_has_no_block_for_it(self, lab):
        lab.says(agent=ONLY_TRANSIT)
        lab.mgr.write_ssh_config()
        assert TRANSIT_ADDRESS not in lab.ssh_config.read_text()
        assert lab.warned() == [
            f"the vm app1 has no address yet on the network boxman reaches "
            f"it through (it reports {TRANSIT_ADDRESS} on another), skipping "
            f"SSH config entry"]

    def test_the_transit_address_still_counts_as_taken_by_this_vm(
            self, tmp_path, fake_shell):
        """A stopped VM keeps its earlier block, unless a running VM now
        reports that block's address: ssh would log in to the wrong guest.
        That holds for an address app1 reports while its own is not there."""
        lab = Lab(tmp_path, fake_shell, more_vms=("app2",))
        lab.states[APP2] = "running"
        lab.says(lease=MGMT_LEASE)
        fake_shell.on("virsh", "domifaddr", APP2, "--source=lease", stdout=table(
            ("vnet9", "52:54:00:11:02:09", "ipv4", f"{TRANSIT_ADDRESS}/24")))
        lab.mgr.write_ssh_config()
        assert f"Hostname {TRANSIT_ADDRESS}\n" in lab.ssh_config.read_text()

        lab.states[APP2] = "shut off"
        lab.says(lease=NOTHING, agent=ONLY_TRANSIT)
        lab.mgr.write_ssh_config(vm_states=dict(lab.states))
        assert TRANSIT_ADDRESS not in lab.ssh_config.read_text()
        assert ("its earlier address 10.10.1.10 is now cluster_1/app1's"
                in " ".join(lab.warned()))

    def test_the_summary_offers_no_direct_line_to_the_transit_address(
            self, lab):
        lab.says(agent=ONLY_TRANSIT)
        lab.mgr.connect_info()
        said = [call.args[0] for call in lab.mgr.logger.status.call_args_list]
        assert f"    enp7s0: {TRANSIT_ADDRESS}" in said
        assert not [line for line in said if "direct: ssh" in line]

    def test_the_key_is_not_copied_to_the_transit_address(self, lab):
        lab.says(agent=ONLY_TRANSIT)
        assert lab.mgr._push_ssh_keys() == [
            "ssh key not added to cluster_1/app1: it is running but has no "
            "ip address"]


class TestAVmWithNoNicOnANetworkBoxmanRunsDhcpOn:
    """R2: lease, then arp, then the agent, and the first address found."""

    @pytest.fixture(params=[
        ([], None),
        ([adapter("bx_inter_a", TRANSIT_MAC)], None),
        ([adapter(MGMT, MGMT_MAC, is_global=True)],
         {"other": network()}),
        (ROUTED, {"mgmt": network(dhcp=False)}),
        (ROUTED, {"mgmt": {"mode": "bridge", "bridge": {"name": "br0"},
                           "ip": network()["ip"]}}),
        (ROUTED, {}),
    ], ids=["no-adapters", "a-shared-bridge-only", "a-global-adapter",
            "a-network-with-no-dhcp", "an-existing-host-bridge",
            "no-networks"])
    def lab(self, request, tmp_path, fake_shell) -> Lab:
        adapters, networks = request.param
        return Lab(tmp_path, fake_shell, adapters=adapters, networks=networks)

    def test_is_reached_at_the_first_address_any_source_reports(self, lab):
        lab.says(agent=ONLY_TRANSIT)
        assert lab.address == TRANSIT_ADDRESS
        assert lab.asked("domiflist") == 0

    def test_a_lease_comes_before_what_the_agent_reports(self, lab):
        lab.says(lease=MGMT_LEASE, agent=ONLY_TRANSIT)
        assert lab.address == MGMT_ADDRESS
        assert [call.argv[-1] for call in lab.shell.runs("virsh", "domifaddr")
                ] == ["--source=lease"]

    def test_the_wait_ends_on_that_address(self, lab, monkeypatch):
        lab.says(agent=ONLY_TRANSIT)
        monkeypatch.setattr("boxman.manager_parts.networks.time.sleep",
                            pytest.fail)
        assert lab.mgr.wait_for_vm_ips([APP1]) is True


class TestAFixedAddressOnTheManagementNic:
    """R3: no lease is coming for it, and it is still that NIC's address."""

    STATIC = "192.168.10.77"

    def test_is_found_from_the_agent_by_the_nics_mac(self, lab):
        lab.says(agent=table(
            ("enp7s0", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
            ("enp1s0", MGMT_MAC, "ipv4", f"{self.STATIC}/24")))
        assert lab.address == self.STATIC

    def test_is_found_in_the_arp_table_before_the_agent_is_asked(self, lab):
        lab.says(arp=table(("vnet4", TRANSIT_MAC, "ipv4", TRANSIT_ADDRESS),
                           ("vnet3", MGMT_MAC, "ipv4", self.STATIC)),
                 agent=ONLY_TRANSIT)
        assert lab.address == self.STATIC
        assert [call.argv[-1] for call in lab.shell.runs("virsh", "domifaddr")
                ] == ["--source=lease", "--source=arp"]

    def test_when_it_is_a_further_address_of_the_nic(self, lab):
        """The agent gives an interface a row per address, and ``-`` for the
        name and the MAC on every row after the first."""
        lab.says(agent=table(
            ("enp7s0", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
            ("enp1s0", MGMT_MAC, "ipv6", "fe80::5054:ff:fe11:101/64"),
            ("-", "-", "ipv4", f"{self.STATIC}/24"),
            ("-", "-", "ipv4", "192.168.10.78/24")))
        assert lab.address == self.STATIC

    @pytest.mark.parametrize("listed, reported", [
        ("52:54:00:AB:CD:01", "52:54:00:ab:cd:01"),
        ("52:54:00:ab:cd:01", "52:54:00:AB:CD:01"),
    ], ids=["upper-in-domiflist", "upper-from-the-agent"])
    def test_whatever_the_case_of_the_mac(
            self, lab, fake_shell, listed, reported):
        fake_shell.on("virsh", "domiflist", stdout=domiflist(
            ("vnet3", "network", MGMT, listed),
            ("vnet4", "bridge", "bx_inter_a", TRANSIT_MAC)))
        lab.says(agent=table(
            ("enp7s0", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
            ("enp1s0", reported, "ipv4", f"{self.STATIC}/24")))
        assert lab.address == self.STATIC

    def test_the_wait_ends_on_it(self, lab, monkeypatch):
        lab.says(agent=table(
            ("enp7s0", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
            ("enp1s0", MGMT_MAC, "ipv4", f"{self.STATIC}/24")))
        monkeypatch.setattr("boxman.manager_parts.networks.time.sleep",
                            pytest.fail)
        assert lab.mgr.wait_for_vm_ips([APP1]) is True


class TestTwoNicsAndNoFixedAddress:
    """Both on networks boxman runs DHCP on: unchanged, the first NIC's."""

    DATA_MAC, DATA_ADDRESS = "52:54:00:11:01:03", "192.168.30.9"
    LEASES = table(("vnet3", MGMT_MAC, "ipv4", f"{MGMT_ADDRESS}/24"),
                   ("vnet5", DATA_MAC, "ipv4", f"{DATA_ADDRESS}/24"))

    def _lab(self, tmp_path, fake_shell, *adapters) -> Lab:
        lab = Lab(tmp_path, fake_shell, adapters=list(adapters),
                  networks={"mgmt": network(), "data": network()})
        fake_shell.on("virsh", "domiflist", stdout=domiflist(
            ("vnet3", "network", MGMT, MGMT_MAC),
            ("vnet5", "network", DATA, self.DATA_MAC)))
        lab.says(lease=self.LEASES)
        return lab

    def test_the_address_is_the_one_it_was(self, tmp_path, fake_shell):
        lab = self._lab(tmp_path, fake_shell, adapter("mgmt"), adapter("data"))
        reported = lab.mgr.provider.get_vm_ip_addresses(APP1)
        assert reported == {"vnet3": MGMT_ADDRESS, "vnet5": self.DATA_ADDRESS}
        assert lab.address == next(iter(reported.values())) == MGMT_ADDRESS

    def test_the_config_lists_it_and_every_address_is_known_as_the_vms(
            self, tmp_path, fake_shell):
        lab = self._lab(tmp_path, fake_shell, adapter("mgmt"), adapter("data"))
        lab.mgr.write_ssh_config()
        assert f"Hostname {MGMT_ADDRESS}\n" in lab.ssh_config.read_text()
        assert lab.warned() == []

    def test_the_first_adapter_decides_not_the_first_lease(
            self, tmp_path, fake_shell):
        lab = self._lab(tmp_path, fake_shell, adapter("data"), adapter("mgmt"))
        assert lab.address == self.DATA_ADDRESS

    def test_the_wait_is_for_the_first_adapters_lease(
            self, tmp_path, fake_shell, monkeypatch):
        lab = self._lab(tmp_path, fake_shell, adapter("mgmt"), adapter("data"))
        lab.says(lease=table(
            ("vnet5", self.DATA_MAC, "ipv4", f"{self.DATA_ADDRESS}/24")))
        monkeypatch.setattr("boxman.manager_parts.networks.time.sleep",
                            lambda seconds: lab.says(lease=self.LEASES))
        assert lab.mgr.wait_for_vm_ips([APP1]) is True
        assert lab.address == MGMT_ADDRESS


class TestWhichNetworkAVmIsReachedThrough:
    """The config's side of the choice, with no command run."""

    def _network(self, adapters, networks=None, cluster="cluster_1") -> str | None:
        mgr = make_bare_manager({
            "project": "demo",
            "shared_networks": {"bx_inter_a": {"bridge": "bx_inter_a"}},
            "clusters": {
                "cluster_1": {"networks": ({"mgmt": network()}
                                           if networks is None else networks),
                              "vms": {}},
                "cluster_2": {"networks": {"mgmt": network()}, "vms": {}},
            },
        }, LibVirtSession(config={"provider": {"libvirt": {}}}))
        return mgr._ssh_network(cluster, {"network_adapters": adapters})

    def test_the_first_adapter_on_a_network_with_dhcp(self):
        assert self._network([adapter("bx_inter_a"), adapter("mgmt")]) == MGMT

    def test_of_two_such_adapters_the_first_in_the_vms_order(self):
        both = {"mgmt": network(), "data": network()}
        assert self._network([adapter("data"), adapter("mgmt")], both) == DATA
        assert self._network([adapter("mgmt"), adapter("data")], both) == MGMT

    def test_a_network_named_with_its_cluster(self):
        assert self._network([adapter("cluster_2::mgmt")]) == (
            "bprj__demo__bprj__clstr__cluster_2__clstr__mgmt")

    def test_an_adapter_provisioning_has_resolved_in_place(self):
        """resolve_adapter_network() rewrites ``network_source`` to the full
        name, before the ssh steps of the same run."""
        resolved = adapter("mgmt")
        mgr = make_bare_manager({"project": "demo", "clusters": {}})
        mgr.resolve_adapter_network(resolved, "cluster_1")
        assert resolved["network_source"] == MGMT
        assert self._network([resolved]) == MGMT

    def test_reservations_alone_are_dhcp_too(self):
        hosts = network(dhcp=False)
        hosts["ip"]["dhcp"] = {"hosts": [{"mac": MGMT_MAC,
                                          "ip": "192.168.10.10"}]}
        assert self._network([adapter("mgmt")], {"mgmt": hosts}) == MGMT

    @pytest.mark.parametrize("adapters, networks", [
        ([], None),
        ([adapter("bx_inter_a")], None),
        ([adapter("mgmt")], {"mgmt": network(dhcp=False)}),
        ([adapter("mgmt")], {"mgmt": {"mode": "bridge",
                                      "ip": network()["ip"]}}),
        ([adapter("mgmt", is_global=True)], None),
        ([adapter("other::cluster_1::mgmt")], None),
        ([adapter("a::b::c::d")], None),
        ([{"name": "adapter_1"}], None),
    ], ids=["no-adapters", "a-shared-bridge", "no-dhcp", "a-host-bridge",
            "global", "another-project", "not-a-name", "no-source"])
    def test_none_when_no_adapter_is_on_one(self, adapters, networks):
        assert self._network(adapters, networks) is None


class TestTheSessionsAnswerForOneNetwork:
    """get_vm_ip_addresses(vm, network=...), with virsh answered."""

    @pytest.fixture
    def session(self, lab) -> LibVirtSession:
        return lab.mgr.provider

    def test_only_the_addresses_of_the_nic_on_it(self, lab, session):
        lab.says(lease=table(
            ("vnet4", TRANSIT_MAC, "ipv4", f"{TRANSIT_ADDRESS}/24"),
            ("vnet3", MGMT_MAC, "ipv4", f"{MGMT_ADDRESS}/24")))
        assert session.get_vm_ip_addresses(APP1, network=MGMT) == {
            "vnet3": MGMT_ADDRESS}

    def test_a_source_with_nothing_for_that_nic_is_passed_over(
            self, lab, session):
        lab.says(lease=table(("vnet4", TRANSIT_MAC, "ipv4", TRANSIT_ADDRESS)),
                 arp=table(("vnet4", TRANSIT_MAC, "ipv4", TRANSIT_ADDRESS)),
                 agent=table(("enp1s0", MGMT_MAC, "ipv4", "192.168.10.77/24")))
        assert session.get_vm_ip_addresses(APP1, network=MGMT) == {
            "enp1s0": "192.168.10.77"}

    def test_nothing_while_no_source_has_an_address_for_it(self, lab, session):
        lab.says(agent=ONLY_TRANSIT)
        assert session.get_vm_ip_addresses(APP1, network=MGMT) == {}

    @pytest.mark.parametrize("listing", [
        dict(stdout=domiflist(("vnet4", "bridge", "bx_inter_a", TRANSIT_MAC))),
        dict(stdout=domiflist(("vnet3", "network", MGMT, "-"))),
        dict(stderr="error: failed to get domain", code=1),
    ], ids=["no-nic-on-it", "a-nic-with-no-mac", "the-list-fails"])
    def test_a_vm_with_no_nic_there_is_answered_as_with_no_network(
            self, lab, session, fake_shell, listing):
        fake_shell.on("virsh", "domiflist", **listing)
        lab.says(agent=ONLY_TRANSIT)
        assert session.get_vm_ip_addresses(APP1, network=MGMT) == {
            "enp7s0": TRANSIT_ADDRESS}

    def test_with_no_network_the_nics_are_not_listed(self, lab, session):
        lab.says(agent=ONLY_TRANSIT)
        assert session.get_vm_ip_addresses(APP1) == {"enp7s0": TRANSIT_ADDRESS}
        assert lab.asked("domiflist") == 0

    def test_with_no_network_a_further_address_is_not_taken_as_before(
            self, lab, session):
        lab.says(agent=table(
            ("enp1s0", MGMT_MAC, "ipv6", "fe80::5054:ff:fe11:101/64"),
            ("-", "-", "ipv4", "192.168.10.77/24")))
        assert session.get_vm_ip_addresses(APP1) == {}


class TestTheRowsOfDomifaddr:

    def test_a_row_per_address_with_the_interface_it_belongs_to(self):
        assert parse_domifaddr(table(
            ("lo", "00:00:00:00:00:00", "ipv4", "127.0.0.1/8"),
            ("-", "-", "ipv6", "::1/128"),
            ("enp1s0", "52:54:00:AB:CD:01", "ipv4", "192.168.10.50/24"),
            ("-", "-", "ipv6", "fe80::1/64"))) == [
            DomifaddrRow("lo", "00:00:00:00:00:00", "127.0.0.1/8", False),
            DomifaddrRow("lo", "00:00:00:00:00:00", "::1/128", True),
            DomifaddrRow("enp1s0", "52:54:00:ab:cd:01", "192.168.10.50/24", False),
            DomifaddrRow("enp1s0", "52:54:00:ab:cd:01", "fe80::1/64", True)]

    @pytest.mark.parametrize("output", ["", HEAD, HEAD + "\n", "error\n"])
    def test_no_rows(self, output):
        assert parse_domifaddr(output) == []
