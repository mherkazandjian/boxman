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

The host is the fake of ``test_workspace_user_files``. The template is one it
does not have, so a first ``up`` builds it: the build is recorded here, and
the template is the host's from then on.
"""

from __future__ import annotations

import logging
import os
import time

import pytest

from boxman.config_cache import BoxmanCache
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.net import Network
from conftest import _run_cli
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
        "bridge, nat, route"),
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


class Lab:
    """The project, the fake host, and boxman run on them through
    ``main()``; the templates it built, and the projects it registered."""

    def __init__(self, tmp_path, fake_shell, captured_logs) -> None:
        self.tmp, self.shell, self.logs = tmp_path, fake_shell, captured_logs
        self.ws = tmp_path / "ws"
        self.conf = tmp_path / "conf.yml"
        self.host = Host(tmp_path / "host.json", self.ws / "id_ed25519_boxman")
        fake_shell.on(when=lambda call: True, does=self.host.answer)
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
