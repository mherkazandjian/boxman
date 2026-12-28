"""
A network's config is checked before anything is made, through ``main()``.

A ``networks:`` block was checked only where its network was defined. On a
project's first ``up`` that is after the project is registered in the cache
and its templates are built: a ``bridge.stp`` typo, two networks pinned to one
bridge or left with one address, a mode boxman has not, a dhcp reservation
outside its network ended that ``up``, most of them in a traceback, with the
project registered all the same. The ``up`` after the fix was then refused:
"already registered in the cache. Use --force". ``up`` on a project that is
there, and ``update``, said it only from inside the network reconcile, after
the other networks had been asked about, in several lines.

Each is now refused by ``validate_network_config()`` with the other
config-only checks of ``provision``, ``up`` and ``update``: one line, exit 2,
no command run, no cache entry, no template. What needs the host to answer (a
bridge or an address another network of the host's, or of another project,
holds) is still found where the network is defined.

A network's name, a key of a cluster's ``networks:`` or of
``shared_networks:``, is a string, and YAML reads ``1:``, ``yes:`` or ``~:``
as none. That is the file's structure, not a network's value: it is refused as
the config is loaded, so every verb refuses it, having run nothing.

A ``shared_networks:`` entry's values (``bridge``, ``mtu``, ``stp``,
``disable_netfilter``), and the block under the docker runtime, were refused
where the bridges are made: on a first ``up`` once the project was registered
and its template built. They are now refused with the networks', in the same
words, before anything is made. So is a key of an entry that no reader reads
(``stpp:``), which was ignored, an ``mtu`` under 68 or over 65535, which the
kernel refused for a bridge once it was made, and two entries that set one
bridge differently, of which the last won. What only the host can refuse,
where the bridge is made, is one line too, not a traceback.

The host is the fake of ``test_workspace_user_files``, and it sets a bridge's
``mtu`` as the kernel does. The template is one it does not have, so a first
``up`` builds it: the build is recorded here, and the template is the host's
from then on.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest
import yaml

from boxman.config_cache import BoxmanCache
from boxman.exceptions import ConfigError
from boxman.hostnet import shared_bridges
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.net import Network
from boxman.runtime.docker_compose import DockerComposeRuntime
from conftest import _run_cli
from fakes.shell import Answer
from test_workspace_user_files import CONF_VARS, DOMAIN, PROJECT, Host

pytestmark = pytest.mark.unit

TEMPLATE = "net-tpl"
CONF = """\
project: {project}
workspace:
  path: {ws}
provider:
  libvirt:
    use_sudo: false
templates:
  base:
    name: {template}
    image:
      uri: http://images.invalid/base.img
clusters:
  c1:
    workdir: {ws}/c1
    base_image: {template}
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
{networks}    vms:
      vm01:
        hostname: vm01
        network_adapters:
          - name: adapter_1
            network_source: mgmt
"""
#: the network the VM is on, as the fix leaves it
GOOD = """\
      mgmt:
        mode: nat
        ip:
          address: 10.77.0.1
          netmask: 255.255.255.0
          dhcp:
            range: {start: 10.77.0.10, end: 10.77.0.100}
"""
#: a networks: block each, and the one line it is refused in
BAD = {
    "stp-typo": (
        "      mgmt:\n        mode: nat\n        bridge: {stp: enabled}\n",
        "network c1/mgmt: bridge stp must be on or off, got 'enabled'"),
    "one-bridge-pinned-twice": (
        "      mgmt:\n        bridge: {name: l2lab0}\n"
        "        ip: {address: 10.77.0.1}\n"
        "      data:\n        bridge: {name: l2lab0}\n"
        "        ip: {address: 10.78.0.1}\n",
        "network c1/data: bridge l2lab0 is network c1/mgmt's too; each "
        "network needs its own"),
    "one-address-twice": (
        "      mgmt:\n        ip: {address: 10.77.0.1}\n"
        "      data:\n        mode: route\n        ip: {address: 10.77.0.1}\n",
        "network c1/data: address 10.77.0.1 is network c1/mgmt's too; each "
        "network needs its own"),
    "the-default-address-twice": (
        "      mgmt:\n        mode: nat\n      data:\n        mode: nat\n",
        "network c1/data: address 192.168.254.1 (the default: it sets no "
        "ip.address) is network c1/mgmt's too; each network needs its own"),
    "a-mode-boxman-has-not": (
        "      mgmt:\n        mode: open\n",
        "network c1/mgmt: unsupported forward mode 'open'; supported modes: "
        "bridge, isolated, nat, route"),
    "bridge-mode-without-a-bridge": (
        "      mgmt:\n        mode: bridge\n",
        "network c1/mgmt: mode 'bridge' requires an existing Linux bridge "
        "name at bridge.name"),
    "bridge-mode-with-an-address": (
        "      mgmt:\n        mode: bridge\n        bridge: {name: br0}\n"
        "        ip: {address: 10.77.0.1}\n",
        "network c1/mgmt: mode 'bridge' uses addressing and link settings "
        "from the existing host bridge; remove: ip"),
    "a-bridge-that-is-no-mapping": (
        "      mgmt:\n        bridge: l2lab0\n",
        "network c1/mgmt: bridge must be a mapping"),
    "a-reservation-outside-its-network": (
        "      mgmt:\n        ip:\n          address: 10.77.0.1\n"
        "          netmask: 255.255.255.0\n"
        "          dhcp:\n"
        "            hosts: [{mac: '52:54:00:00:00:01', ip: 10.88.0.5}]\n",
        "network c1/mgmt: the dhcp reservation 10.88.0.5 for "
        "52:54:00:00:00:01 is outside the network 10.77.0.0/24"),
    "a-network-that-is-no-mapping": (
        "      mgmt:\n",
        "network c1/mgmt: must be a mapping, got None"),
}


def bridge_mtu(call) -> Answer | None:
    """``ip link set dev <br> mtu <n>`` as the kernel answers it for a bridge
    (``ip -d link``: minmtu 68, maxmtu 65535)."""
    mtu = int(call.argv[call.argv.index("mtu") + 1])
    if mtu < 68:
        return Answer(stderr="Error: mtu less than device minimum.\n", code=2)
    if mtu > 65535:
        return Answer(stderr="Error: mtu greater than device maximum.\n",
                      code=2)
    return None


class Lab:
    """The project, the fake host, and boxman run on them through
    ``main()``; the templates it built, and the projects it registered."""

    def __init__(self, tmp_path, fake_shell, captured_logs) -> None:
        self.tmp, self.shell, self.logs = tmp_path, fake_shell, captured_logs
        self.ws = tmp_path / "ws"
        self.conf = tmp_path / "conf.yml"
        self.host = Host(tmp_path / "host.json", self.ws / "id_ed25519_boxman")
        fake_shell.on(when=lambda call: True, does=self.host.answer)
        fake_shell.on("ip", "link", "set", "mtu", does=bridge_mtu)
        (tmp_path / "boxman.yml").write_text("runtime: local\n")
        #: the templates each build was asked for
        self.built: list[list[str]] = []

    def build(self, manager, requested=None, force=False, errors=None):
        """``_create_templates_impl``: the template is the host's after."""
        self.built.append(list(requested or []))
        state = self.host.state()
        state["domains"][TEMPLATE] = "shut off"
        self.host.save(state)
        return []

    def write(self, networks: str) -> None:
        self.conf.write_text(CONF.format(project=PROJECT, ws=self.ws,
                                         template=TEMPLATE, networks=networks))

    def boxman(self, *argv: str) -> int:
        for name in CONF_VARS:
            os.environ.pop(name, None)
        self.logs.clear()
        self.shell.calls.clear()
        return _run_cli(["--boxman-conf", str(self.tmp / "boxman.yml"),
                         "--conf", str(self.conf), *argv])

    def errors(self) -> list[str]:
        return [r.getMessage() for r in self.logs.records
                if r.levelno >= logging.ERROR]

    def registered(self) -> bool:
        cache = BoxmanCache()
        cache.read_projects_cache()
        return PROJECT in cache.projects


@pytest.fixture
def lab(tmp_path, monkeypatch, fake_shell, captured_logs) -> Lab:
    for name in CONF_VARS:
        # recorded as unset, so what boxman sets is undone after the test
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.chdir(tmp_path)
    made = Lab(tmp_path, fake_shell, captured_logs)
    monkeypatch.setattr(BoxmanManager, "_create_templates_impl",
                        lambda manager, *a, **k: made.build(manager, *a, **k))
    return made


@pytest.mark.parametrize("case", sorted(BAD))
class TestAFirstUp:

    def test_is_refused_with_nothing_made(self, lab, case):
        networks, refusal = BAD[case]
        lab.write(networks)

        assert lab.boxman("up") == 2

        assert lab.errors() == [refusal]
        assert lab.shell.calls == []
        assert lab.built == []
        assert not lab.registered()

    def test_corrected_needs_no_force(self, lab, case):
        lab.write(BAD[case][0])
        lab.boxman("up")
        lab.write(GOOD)

        assert lab.boxman("up") == 0, lab.errors()

        assert lab.built == [["base"]]
        assert lab.registered()
        assert lab.host.state()["domains"][DOMAIN] == "running"


def test_provision_is_refused_with_nothing_made(lab):
    networks, refusal = BAD["one-bridge-pinned-twice"]
    lab.write(networks)

    assert lab.boxman("provision") == 2

    assert lab.errors() == [refusal]
    assert lab.shell.calls == []
    assert not lab.registered()


@pytest.mark.parametrize("case", sorted(BAD))
@pytest.mark.parametrize("verb", [["up"], ["update", "-y"]],
                         ids=["up", "update"])
def test_on_a_project_that_is_there_nothing_is_asked(lab, verb, case):
    """Refused before the reconcile asks libvirt about any network, the
    good ones included, and before a shared bridge is made."""
    lab.write(GOOD)
    assert lab.boxman("up") == 0, lab.errors()
    networks = lab.host.state()["networks"]
    lab.write(BAD[case][0])

    assert lab.boxman(*verb) == 2

    assert lab.errors() == [BAD[case][1]]
    assert lab.shell.calls == []
    assert lab.host.state()["networks"] == networks


#: a network's name YAML reads as no string: as written, and as the line says
KEYS = {
    "a-number": ("1", "a number (1)"),
    "a-fraction": ("1.5", "a number (1.5)"),
    "yes": ("yes", "a boolean (true)"),
    "off": ("off", "a boolean (false)"),
    "null": ("~", "nothing (null)"),
}
#: the block a network's name is a key of
BLOCKS = {"networks": "clusters.c1.networks", "shared": "shared_networks"}


def write_keyed(lab: Lab, block: str, key: str) -> None:
    """The config, with one more network in *block*, named by *key*."""
    if block == "networks":
        lab.write(GOOD + f"      {key}:\n        mode: route\n"
                  "        ip: {address: 10.78.0.1}\n")
        return
    lab.write(GOOD)
    lab.conf.write_text(lab.conf.read_text().replace(
        "clusters:\n",
        f"shared_networks:\n  {key}:\n    bridge: br-lab\nclusters:\n", 1))


def keyed_refusal(block: str, key: str) -> str:
    return (f"{BLOCKS[block]} has a key that is {KEYS[key][1]}; a network's "
            f"name must be a string: put it in quotes")


@pytest.mark.parametrize("key", sorted(KEYS))
@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_a_name_that_is_no_string_on_a_first_up(lab, block, key):
    """A cluster's ended in an AttributeError traceback, once the project
    was registered and its template built; a shared network's bridge was
    made, with nothing able to name it."""
    write_keyed(lab, block, KEYS[key][0])

    assert lab.boxman("up") == 2

    assert lab.errors() == [keyed_refusal(block, key)]
    assert lab.shell.calls == []
    assert lab.built == []
    assert not lab.registered()


#: the argv of verbs that load the project config, by a name for each
ARGV = {"conf": ["conf"], "ps": ["ps"], "provision": ["provision"],
        "update": ["update", "-y"], "deprovision": ["deprovision"],
        "destroy": ["destroy", "-y"], "snapshot-list": ["snapshot", "list"],
        "control-start": ["control", "start"], "ssh": ["ssh", "vm01"]}


@pytest.mark.parametrize("verb", sorted(ARGV))
@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_a_name_that_is_no_string_on_each_verb(lab, block, verb):
    """Refused as the config is loaded: by the verbs that only look too."""
    write_keyed(lab, block, "1")

    assert lab.boxman(*ARGV[verb]) == 2

    assert lab.errors() == [keyed_refusal(block, "a-number")]
    assert lab.shell.calls == []


@pytest.mark.parametrize("verb", [["up"], ["update", "-y"], ["destroy", "-y"]],
                         ids=["up", "update", "destroy"])
@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_a_name_that_is_no_string_on_a_project_that_is_there(lab, block, verb):
    """A cluster's ended up and update in a traceback, and destroy at its
    networks, the project left registered."""
    lab.write(GOOD)
    assert lab.boxman("up") == 0, lab.errors()
    networks = lab.host.state()["networks"]
    write_keyed(lab, block, "1")

    assert lab.boxman(*verb) == 2

    assert lab.errors() == [keyed_refusal(block, "a-number")]
    assert lab.shell.calls == []
    assert lab.host.state()["networks"] == networks
    assert lab.registered()


@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_a_name_in_quotes_is_a_name(lab, block):
    write_keyed(lab, block, "'1'")

    assert lab.boxman("up") == 0, lab.errors()

    assert lab.built == [["base"]]
    if block == "networks":
        assert (f"bprj__{PROJECT}__bprj__clstr__c1__clstr__1"
                in lab.host.state()["networks"])
    else:
        assert lab.shell.ran("ip", "link", "set", "dev", "br-lab", "up")


#: what the shared bridge's own values must match
PATTERN = "must match ^[a-zA-Z0-9_.-]{1,15}$ (kernel IFNAMSIZ 15-char limit)"
#: the keys an entry takes, as a refusal of any other names them
TAKES = ("(an entry takes bridge, mtu, stp, disable_netfilter, subnet, gateway, "
         "ip_range, compose_extra)")
#: entries under shared_networks: each, and the one line they are refused in
SHARED_BAD = {
    "no-bridge": (
        "  lab1:\n    mtu: 9000\n",
        "shared_networks['lab1'] missing required 'bridge' key"),
    "a-bridge-name-too-long": (
        "  lab1:\n    bridge: br-name-much-too-long\n",
        f"shared_networks['lab1']: invalid bridge name "
        f"'br-name-much-too-long': {PATTERN}"),
    "a-bridge-name-that-is-a-number": (
        "  lab1:\n    bridge: 1234\n",
        "shared_networks['lab1']: invalid bridge name 1234: it is a number, "
        "not a string: put it in quotes"),
    "a-bridge-name-that-is-a-boolean": (
        "  lab1:\n    bridge: yes\n",
        "shared_networks['lab1']: invalid bridge name True: it is a boolean, "
        "not a string: put it in quotes"),
    "mtu-negative": (
        "  lab1:\n    bridge: br-lab\n    mtu: -1\n",
        "shared_networks['lab1']: 'mtu' must be a positive integer, got -1"),
    "stp-typo": (
        "  lab1:\n    bridge: br-lab\n    stp: enabled\n",
        "shared_networks['lab1']: 'stp' must be on or off, got 'enabled'"),
    "disable-netfilter-with-no-value": (
        "  lab1:\n    bridge: br-lab\n    disable_netfilter:\n",
        "shared_networks['lab1']: 'disable_netfilter' must be on or off, "
        "got None"),
    "a-bad-second-entry": (
        "  lab0:\n    bridge: br-lab\n  lab1:\n    bridge: br-name-much-too-long\n",
        f"shared_networks['lab1']: invalid bridge name "
        f"'br-name-much-too-long': {PATTERN}"),
    "a-key-nothing-reads": (
        "  lab1:\n    bridge: br-lab\n    stpp: on\n",
        f"shared_networks['lab1']: unknown key 'stpp' {TAKES}"),
    "a-misspelt-bridge": (
        "  lab1:\n    brdige: br-lab\n",
        f"shared_networks['lab1']: unknown key 'brdige' {TAKES}"),
    "an-mtu-a-bridge-does-not-take": (
        "  lab1:\n    bridge: br-lab\n    mtu: 67\n",
        "shared_networks['lab1']: 'mtu' must be at least 68, the least a "
        "Linux bridge takes, got 67"),
    "an-mtu-over-what-a-bridge-takes": (
        "  lab1:\n    bridge: br-lab\n    mtu: 65536\n",
        "shared_networks['lab1']: 'mtu' must be at most 65535, the most a "
        "Linux bridge takes, got 65536"),
    "one-bridge-with-two-mtus": (
        "  lab1:\n    bridge: br-lab\n    mtu: 9000\n"
        "  lab2:\n    bridge: br-lab\n    mtu: 1500\n",
        "shared_networks['lab2']: bridge 'br-lab' is another entry's too, and "
        "they set it differently: 'mtu' is 1500 here and 9000 in "
        "shared_networks['lab1'] (give both the same, or set it in one)"),
    "one-bridge-set-two-ways-in-two-keys": (
        "  lab0:\n    bridge: br-lab\n    stp: on\n"
        "  lab1:\n    bridge: br-lab\n    disable_netfilter: off\n"
        "  lab2:\n    bridge: br-lab\n    stp: 'no'\n    disable_netfilter: on\n",
        "shared_networks['lab2']: bridge 'br-lab' is another entry's too, and "
        "they set it differently: 'stp' is off here and on in "
        "shared_networks['lab0'], 'disable_netfilter' is on here and off in "
        "shared_networks['lab1'] (give both the same, or set it in one)"),
}
#: the shared network as the fix leaves it
SHARED_GOOD = "  lab1:\n    bridge: br-lab\n"
DOCKER_REFUSAL = (
    "shared_networks is not supported with the docker runtime: the 1 "
    "declared bridge(s) would be created on the host, while the VMs run in "
    "the runtime container's network namespace and cannot see them. Use "
    "`--runtime local`, or drop the shared_networks block.")


def write_shared(lab: Lab, entries: str) -> None:
    """The config, with *entries* under ``shared_networks:``."""
    lab.write(GOOD)
    lab.conf.write_text(lab.conf.read_text().replace(
        "clusters:\n", f"shared_networks:\n{entries}clusters:\n", 1))


@pytest.mark.parametrize("case", sorted(SHARED_BAD))
class TestASharedNetworkOnAFirstUp:
    """Refused where its bridge was made: once the project was registered
    and its template built, a bridge name that is no string in a TypeError
    traceback, a bad second entry once the first's bridge was up."""

    def test_is_refused_with_nothing_made(self, lab, case):
        entries, refusal = SHARED_BAD[case]
        write_shared(lab, entries)

        assert lab.boxman("up") == 2

        assert lab.errors() == [refusal]
        assert lab.shell.calls == []
        assert lab.built == []
        assert not lab.registered()

    def test_corrected_needs_no_force(self, lab, case):
        write_shared(lab, SHARED_BAD[case][0])
        lab.boxman("up")
        write_shared(lab, SHARED_GOOD)

        assert lab.boxman("up") == 0, lab.errors()

        assert lab.built == [["base"]]
        assert lab.registered()
        assert lab.shell.ran("ip", "link", "set", "dev", "br-lab", "up")


def test_a_shared_network_on_provision(lab):
    entries, refusal = SHARED_BAD["stp-typo"]
    write_shared(lab, entries)

    assert lab.boxman("provision") == 2

    assert lab.errors() == [refusal]
    assert lab.shell.calls == []
    assert not lab.registered()


@pytest.mark.parametrize("case", sorted(SHARED_BAD))
@pytest.mark.parametrize("verb", [["up"], ["update", "-y"]],
                         ids=["up", "update"])
def test_a_shared_network_on_a_project_that_is_there(lab, verb, case):
    """Refused before ``up`` asks libvirt about the VMs, and before the
    first entry's bridge is touched."""
    write_shared(lab, SHARED_GOOD)
    assert lab.boxman("up") == 0, lab.errors()
    networks = lab.host.state()["networks"]
    write_shared(lab, SHARED_BAD[case][0])

    assert lab.boxman(*verb) == 2

    assert lab.errors() == [SHARED_BAD[case][1]]
    assert lab.shell.calls == []
    assert lab.host.state()["networks"] == networks
    assert lab.registered()


COMPOSE = """\
version: '2.0'
project: {project}
workspace:
  path: {ws}
shared_networks:
{entries}clusters:
  web:
    provider: docker-compose
    boxes:
      app:
        image: alpine:3
"""


def test_a_shared_network_of_a_project_with_no_libvirt_network(lab):
    """Checked with or without a network of a cluster to check: a project
    of containers ended its first ``up`` registered."""
    entries, refusal = SHARED_BAD["mtu-negative"]
    lab.conf.write_text(COMPOSE.format(project=PROJECT, ws=lab.ws,
                                       entries=entries))

    assert lab.boxman("up") == 2

    assert lab.errors() == [refusal]
    assert lab.shell.calls == []
    assert not lab.registered()

    lab.conf.write_text(COMPOSE.format(project=PROJECT, ws=lab.ws,
                                       entries=SHARED_GOOD))
    assert lab.boxman("up") == 0, lab.errors()
    assert lab.shell.ran("ip", "link", "set", "dev", "br-lab", "up")


#: an entry with every key it takes
EVERY_KEY = ("  lab1:\n    bridge: br-lab\n    mtu: 9000\n    stp: on\n"
             "    disable_netfilter: 'off'\n    subnet: 10.9.0.0/24\n"
             "    gateway: 10.9.0.1\n    ip_range: 10.9.0.128/25\n"
             "    compose_extra: {labels: {lab: one}}\n")


def test_every_key_an_entry_takes_is_read(lab):
    """None is refused: the bridge's are read by ensure(), the others by
    the compose generator, for a box that attaches the shared network."""
    lab.conf.write_text(
        COMPOSE.format(project=PROJECT, ws=lab.ws, entries=EVERY_KEY).replace(
            "image: alpine:3\n", "image: alpine:3\n        networks: [lab1]\n"))

    assert lab.boxman("up") == 0, lab.errors()

    assert lab.shell.ran("ip", "link", "set", "dev", "br-lab", "mtu", "9000")
    compose = yaml.safe_load((lab.ws / "web" / "docker-compose.yml").read_text())
    assert compose["networks"]["lab1"] == {
        "driver": "macvlan", "driver_opts": {"parent": "br-lab"},
        "ipam": {"config": [{"subnet": "10.9.0.0/24", "gateway": "10.9.0.1",
                             "ip_range": "10.9.0.128/25"}]},
        "labels": {"lab": "one"}}


def test_shared_networks_under_the_docker_runtime(lab, monkeypatch):
    """The runtime and the block are known before anything is made: the
    refusal came where the bridges are made, the project registered and its
    template built first."""
    started = []
    monkeypatch.setattr(DockerComposeRuntime, "ensure_ready",
                        lambda runtime: started.append(runtime.name))
    write_shared(lab, SHARED_GOOD)

    assert lab.boxman("--runtime", "docker", "up") == 2

    assert lab.errors() == [DOCKER_REFUSAL]
    # up's checks of the config come before the runtime is started
    assert started == []
    assert lab.shell.calls == []
    assert lab.built == []
    assert not lab.registered()


#: name -> the command of a shared bridge's the host refuses (its words, after
#: any sudo), its answer, the entry's lines, and what the line says of it
HOST_REFUSES = {
    "making-it": (
        ("ip", "link", "add", "name", "br-lab", "type", "bridge"),
        Answer(stderr="RTNETLINK answers: Operation not permitted\n", code=2),
        "", "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "with-no-sudo-to-be-had": (
        ("ip", "link", "add", "name", "br-lab", "type", "bridge"),
        Answer(stderr="sudo: a terminal is required to read the password\n"
                      "sudo: a password is required\n", code=1),
        "", "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "bringing-it-up": (
        ("ip", "link", "set", "dev", "br-lab", "up"),
        Answer(stderr="RTNETLINK answers: Operation not permitted\n", code=2),
        "", "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "its-mtu": (
        ("ip", "link", "set", "dev", "br-lab", "mtu", "9000"),
        Answer(stderr="RTNETLINK answers: Numerical result out of range\n",
               code=2),
        "    mtu: 9000\n",
        "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "its-stp-on-a-link-that-is-no-bridge": (
        ("ip", "link", "set", "dev", "br-lab", "type", "bridge", "stp_state",
         "1"),
        Answer(stderr="RTNETLINK answers: Operation not supported\n", code=2),
        "    stp: on\n",
        "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "its-accept-rule-saying-nothing": (
        ("iptables", "-t", "filter", "-I", "FORWARD"),
        Answer(code=4), "",
        "shared_networks['lab1']: could not set up bridge 'br-lab'"),
    "the-host-wide-netfilter-switch": (
        ("tee", "/proc/sys/net/bridge/bridge-nf-call-iptables"),
        Answer(stderr="tee: /proc/sys/net/bridge/bridge-nf-call-iptables: "
                      "Permission denied\n", code=1),
        "    disable_netfilter: on\n",
        "shared_networks['lab1']: could not apply disable_netfilter"),
}


def refuse(lab: Lab, case: str) -> tuple[str, str]:
    """The host refuses *case*'s command: how the line starts and ends."""
    words, answer, _lines, what = HOST_REFUSES[case]
    # neither the link nor the rule is there yet: the command is reached
    lab.shell.on("ip", "link", "show", code=1)
    lab.shell.on("iptables", "-t", "filter", "-C", code=1)
    lab.shell.on(*words, stderr=answer.stderr, code=answer.code)
    said = "; ".join(answer.stderr.splitlines()) or "no error output"
    return f"{what}: `", f"` exited {answer.code}: {said}"


@pytest.mark.parametrize("case", sorted(HOST_REFUSES))
class TestTheHostRefusesASharedBridge:
    """Only the host can say it, so it comes where the bridge is made: in an
    UnexpectedExit traceback, exit 1. It is one line, exit 2, naming the
    entry, the command and what it said."""

    @pytest.fixture(autouse=True)
    def br_netfilter(self, monkeypatch):
        """The module is loaded, whatever the host the tests run on has."""
        exists = Path.exists
        monkeypatch.setattr(Path, "exists", lambda path: (
            str(path) == "/proc/sys/net/bridge/bridge-nf-call-iptables"
            or exists(path)))

    def refused(self, lab: Lab, case: str, *argv: str) -> None:
        starts, ends = refuse(lab, case)

        assert lab.boxman(*argv) == 2

        (said,) = lab.errors()
        assert said.startswith(starts), said
        assert said.endswith(ends), said
        # the command it names is the one that was refused, sudo and all
        assert said[len(starts):-len(ends)] in lab.shell.commands

    @pytest.mark.parametrize("verb", ["up", "provision"])
    def test_on_a_first_run(self, lab, verb, case):
        write_shared(lab, SHARED_GOOD + HOST_REFUSES[case][2])

        self.refused(lab, case, verb)

        # and nothing after it: no network of the project's was defined
        assert lab.host.state()["networks"] == []

    @pytest.mark.parametrize("verb", [["up"], ["update", "-y"]],
                             ids=["up", "update"])
    def test_on_a_project_that_is_there(self, lab, verb, case):
        write_shared(lab, SHARED_GOOD + HOST_REFUSES[case][2])
        assert lab.boxman("up") == 0, lab.errors()

        self.refused(lab, case, *verb)


def test_a_containers_projects_bridge_the_host_refuses(lab):
    """A project of docker-compose clusters alone: the bridge comes before
    its containers, and none is brought up without it."""
    lab.conf.write_text(COMPOSE.format(project=PROJECT, ws=lab.ws,
                                       entries=SHARED_GOOD))
    refuse(lab, "making-it")

    assert lab.boxman("up") == 2

    (said,) = lab.errors()
    assert said.startswith("shared_networks['lab1']: could not set up bridge ")
    assert not lab.shell.runs("docker", "compose")


class TestWhatTheSharedCheckLetsThrough:
    """Running nothing: the fake shell has no answer, so a command fails."""

    @pytest.mark.parametrize("shared", [
        None, {}, [],
        {"lab": {"bridge": "br-lab"}},
        {"lab": {"bridge": "a" * 15, "mtu": 9000, "stp": "on",
                 "disable_netfilter": "off"},
         "lab2": {"bridge": "br.100", "stp": False,
                  "disable_netfilter": True},
         "lab3": {"bridge": "br_0", "stp": "NO", "subnet": "10.9.0.0/24"}},
        {"lab": {"bridge": "br-lab", "mtu": 9000, "stp": True,
                 "disable_netfilter": False, "subnet": "10.9.0.0/24",
                 "gateway": "10.9.0.1", "ip_range": "10.9.0.128/25",
                 "compose_extra": {"labels": {"lab": "one"}}}},
        # what the kernel takes for a bridge: minmtu 68, maxmtu 65535
        {"lab": {"bridge": "br-lab", "mtu": 68},
         "lab2": {"bridge": "br-lab2", "mtu": 65535}},
        # one bridge, by two names: alike, in another spelling, or silent
        {"lab": {"bridge": "br-lab", "mtu": 9000, "stp": "on",
                 "disable_netfilter": False},
         "lab2": {"bridge": "br-lab", "mtu": 9000, "stp": True,
                  "disable_netfilter": "no"},
         "lab3": {"bridge": "br-lab"}},
        # its docker networks are each their own: only the bridge is one
        {"lab": {"bridge": "br-lab", "subnet": "10.9.0.0/24"},
         "lab2": {"bridge": "br-lab", "subnet": "10.10.0.0/24"}},
        {"lab": {"bridge": "br-lab", "mtu": 9000},
         "lab2": {"bridge": "br-lab2", "mtu": 1500}},
    ], ids=["none", "empty", "empty-list", "a-bridge", "every-key",
            "the-eight-keys", "the-least-and-the-most-mtu",
            "one-bridge-twice-alike", "one-bridge-two-subnets",
            "two-bridges-two-mtus"])
    def test_the_forms_ensure_takes(self, fake_shell, shared):
        shared_bridges.validate(shared)

        assert fake_shell.calls == []

    def test_every_unknown_key_is_named(self, fake_shell):
        """In the entry's order, a key YAML reads as no string among them."""
        with pytest.raises(ConfigError) as refused:
            shared_bridges.validate(
                {"lab": {"stpp": True, "bridge": "br-lab", 1: "x"}})

        assert str(refused.value) == (
            f"shared_networks['lab']: unknown keys 'stpp', 1 {TAKES}")
        assert fake_shell.calls == []

    def test_a_bad_later_entry_is_refused_before_any_bridge(self, fake_shell):
        """ensure() reads every entry before it touches the first bridge."""
        with pytest.raises(ConfigError) as refused:
            shared_bridges.ensure({"lab0": {"bridge": "br-lab"},
                                   "lab1": {"bridge": "br-lab", "mtu": 0}})

        assert str(refused.value) == (
            "shared_networks['lab1']: 'mtu' must be a positive integer, got 0")
        assert fake_shell.calls == []


class TestWhatTheCheckLetsThrough:
    """Asking nothing: the fake shell has no answer, so a command fails."""

    def test_networks_with_bridges_and_addresses_of_their_own(self, fake_shell):
        Network.validate_config({
            "c1/mgmt": {"ip": {"address": "10.77.0.1"}},
            "c1/data": {"mode": "route", "ip": {"address": "10.78.0.1"}},
            "c2/lab": {"bridge": {"name": "l2lab0"},
                       "ip": {"address": "10.79.0.1"}}})

        assert fake_shell.calls == []

    def test_bridge_mode_networks_on_one_host_bridge(self, fake_shell):
        """Each names a bridge the host has; sharing one is legal."""
        Network.validate_config({
            "c1/a": {"mode": "bridge", "bridge": {"name": "br0"}},
            "c2/b": {"mode": "bridge", "bridge": {"name": "br0"}}})

        assert fake_shell.calls == []
