"""
Whose networks boxman reconciles: those of the clusters whose provider has
networks (``networks`` in ``ProviderSpec.capabilities``), and no other.

A docker-compose cluster's ``networks:`` are Docker's, which ``docker
compose`` makes. ``update`` and ``up`` used to make a libvirt network of the
same name for each of them as well, a NAT network on a ``virbr`` bridge, and
one for each network of a VirtualBox cluster, with its isolation rules.

Each test runs the sub-command through ``main()`` up to the end of the
network reconciliation and stops it there: what follows is not the subject.
Every command succeeds and prints nothing, so no network is there yet,
unless the test says otherwise.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import pytest

from boxman.exceptions import BoxmanError
from boxman.manager import BoxmanManager
from conftest import _run_cli

_VMS = """\
  c1:
    workdir: {ws}/c1
    base_image: some-template
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    networks:
      mgmt:
        network: 10.77.0.0/24
    UNITS:
      vm01:
        hostname: vm01
        network_adapters:
          - network_source: mgmt
"""
#: a Docker network, as ``boxes/hybrid-libvirt-docker-compose`` writes one
_BOXES = """\
  c2:
    provider: docker-compose
    workdir: {ws}/c2
    networks:
      backend:
        driver: bridge
        subnet: 172.31.0.0/24
    boxes:
      web:
        image: debian:12
"""
#: a routed network, which libvirt isolates with iptables rules, and no VM
_NO_VMS = """\
  c2:
    provider: virtualbox
    workdir: {ws}/c2
    networks:
      lab:
        mode: route
        network: 10.88.0.0/24
    vms: {}
"""
_HEAD = ("project: pairs\nworkspace:\n  path: {ws}\n"
         "provider:\n  libvirt:\n    use_sudo: false\n")

LIBVIRT = _HEAD + "clusters:\n" + _VMS.replace("UNITS", "vms")
#: libvirt's c1, and docker-compose's c2 with a network of Docker's
WITH_COMPOSE = "version: '2.0'\n" + _HEAD + "clusters:\n" + _VMS.replace("UNITS", "boxes") + _BOXES
#: libvirt's c1, and VirtualBox's c2 with a network and no VM
WITH_VIRTUALBOX = (_HEAD + "  virtualbox: {}\nclusters:\n"
                   + _VMS.replace("UNITS", "vms") + _NO_VMS)
#: the project boxman ships: libvirt's ``compute``, docker-compose's ``services``
SHIPPED = (Path(__file__).resolve().parent.parent / "boxes"
           / "hybrid-libvirt-docker-compose" / "conf.yml").read_text()

_PAIRS = "bprj__pairs__bprj__clstr__"
#: project -> (the VM that is there, the network to reconcile, the one to leave alone)
PROJECTS = {
    "libvirt": (LIBVIRT, "bprj__pairs__bprj_c1_vm01", _PAIRS + "c1__clstr__mgmt", None),
    "with-compose": (WITH_COMPOSE, "bprj__pairs__bprj_c1_vm01",
                     _PAIRS + "c1__clstr__mgmt", _PAIRS + "c2__clstr__backend"),
    "with-virtualbox": (WITH_VIRTUALBOX, "bprj__pairs__bprj_c1_vm01",
                        _PAIRS + "c1__clstr__mgmt", _PAIRS + "c2__clstr__lab"),
    "shipped-hybrid": (SHIPPED, "bprj__hybrid_libvirt_dc__bprj_compute_node01",
                       "bprj__hybrid_libvirt_dc__bprj__clstr__compute__clstr__mgmt",
                       "bprj__hybrid_libvirt_dc__bprj__clstr__services__clstr__backend"),
}
#: the sub-command, and the state its VM is in: ``up`` reconciles in two places
FLOWS = [("update", None), ("up", "running"), ("up", "shut off")]


@pytest.fixture
def reconciled(monkeypatch) -> list[dict]:
    """What ``reconcile_networks`` returned, each time a sub-command got as
    far as reporting it; the sub-command ends there."""
    returned: list[dict] = []

    def stop(self, results):
        returned.append(dict(results))
        raise BoxmanError("reconciled")
    monkeypatch.setattr(BoxmanManager, "report_network_results", stop)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    return returned


def _boxman(tmp_path, monkeypatch, project: str, *argv: str,
            cache: dict | None = None) -> Path:
    """Run boxman on *project*, on a host whose projects cache is *cache*,
    and return that cache's file."""
    conf, app_conf = tmp_path / "conf.yml", tmp_path / "boxman.yml"
    conf.write_text(project.replace("{ws}", str(tmp_path / "ws")))
    app_conf.write_text("runtime: local\n")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "projects.json").write_text(json.dumps(cache or {}))
    monkeypatch.setattr("boxman.config_cache.DEFAULT_CACHE_DIR", str(cache_dir))
    monkeypatch.chdir(tmp_path)
    assert _run_cli(["--conf", str(conf), "--boxman-conf", str(app_conf), *argv]) == 2
    return cache_dir / "projects.json"


def _there(fake_shell, vm: str, state: str | None) -> None:
    """Every command succeeds and prints nothing; *vm* is in *state*."""
    fake_shell.on(when=lambda call: True)
    if state is not None:
        fake_shell.on("virsh", "list", stdout=(
            f" Id   Name   State\n--------------------\n 1    {vm}   {state}\n"))


def _changes(fake_shell) -> list[str]:
    """What was done to libvirt's networks and to iptables: each ``virsh
    net-*`` command that changes one, from its verb on, and each
    ``iptables`` command that is not a listing."""
    done = []
    for call in fake_shell.calls:
        words = call.command.split()
        verb = next((word for word in words if word.startswith("net-")), None)
        if "virsh" in os.path.basename(call.argv[0]) and verb not in (
                None, "net-list", "net-dumpxml", "net-info"):
            named, *more = words[words.index(verb) + 1:]
            done.append(" ".join([verb, os.path.basename(named), *more]))
        elif "iptables" in words and "-S" not in words and "-C" not in words \
                and "-L" not in words:
            done.append(" ".join(words[words.index("iptables"):]))
    return done


def _said(captured_logs, level: int = logging.WARNING) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno == level]


def _made(network: str) -> list[str]:
    """The commands that define and start *network*."""
    return [f"net-define {network}_net_define.xml", f"net-start {network}",
            f"net-autostart {network}"]


class TestOnlyTheClustersWhoseProviderHasNetworks:

    @pytest.mark.parametrize("verb, state", FLOWS,
                             ids=[f"{verb}-{state}".replace(" ", "-") for verb, state in FLOWS])
    @pytest.mark.parametrize("name", sorted(PROJECTS))
    def test_have_theirs_reconciled(self, tmp_path, monkeypatch, fake_shell,
                                    captured_logs, reconciled, name, verb, state):
        """On every project the one libvirt network is made, as on a project
        of libvirt alone, and nothing is done about the other cluster's."""
        project, vm, mine, not_mine = PROJECTS[name]
        _there(fake_shell, vm, state)
        _boxman(tmp_path, monkeypatch, project, verb, "-v")
        assert reconciled == [{mine: "created"}]
        # the shipped project also has a shared bridge, with a rule of its own
        changes = [change for change in _changes(fake_shell) if "bx_app" not in change]
        assert changes == _made(mine)
        if not_mine is not None:
            assert not any(not_mine in call.command for call in fake_shell.calls)
        # ``up`` reconciles where every VM is running, and where one is not
        assert ("all VMs are already running" in _said(captured_logs, logging.INFO)) \
            == (state == "running")

    def test_update_says_the_virtualbox_cluster_is_skipped_and_it_is(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, reconciled):
        """It has no VM for the handler to be given, so ``update`` goes on
        without it; nothing is then done for its network either, where a
        routed libvirt network was made for it, with its iptables rules."""
        project, vm, mine, not_mine = PROJECTS["with-virtualbox"]
        _there(fake_shell, vm, None)
        _boxman(tmp_path, monkeypatch, project, "update")
        assert ("'update' needs update, which c2 (virtualbox) does not have: "
                "skipped") in _said(captured_logs)
        assert _changes(fake_shell) == _made(mine)
        assert reconciled == [{mine: "created"}]


def _cache_with(stray: str) -> dict:
    """The projects cache once an earlier boxman has made a libvirt network
    for c2, as it recorded one."""
    return {"pairs": {"runtime": "local", "networks": {
        stray: {"ip_address": "192.168.253.1", "bridge_name": "virbr1"}}}}


STRAYS = [name for name in sorted(PROJECTS) if name.startswith("with-")]


def _libvirt_has(fake_shell, stray: str) -> None:
    """libvirt has the network *stray*, until it is undefined: a NAT
    network for the Docker one, a routed one for VirtualBox's ``lab``."""
    gone = []
    mode = "route" if stray.endswith("lab") else "nat"
    fake_shell.on("virsh", "net-list",
                  does=lambda call: "" if gone else stray + "\n")
    fake_shell.on("virsh", "net-dumpxml", stdout=(
        f"<network><name>{stray}</name><forward mode='{mode}'/>"
        f"<bridge name='virbr1'/>"
        f"<ip address='192.168.253.1' netmask='255.255.255.0'/></network>"))
    fake_shell.on("virsh", "net-undefine", does=lambda call: gone.append(1))


class TestANetworkAnEarlierBoxmanMadeForSuchACluster:
    """It is in the projects cache, and no longer among the networks the
    project declares for boxman to reconcile: it is reported, as a network
    dropped from the config is, and ``--prune-networks`` removes it."""

    @pytest.mark.parametrize("verb, state", FLOWS,
                             ids=[f"{verb}-{state}".replace(" ", "-") for verb, state in FLOWS])
    @pytest.mark.parametrize("name", STRAYS)
    def test_is_reported_and_left_alone(self, tmp_path, monkeypatch, fake_shell,
                                        captured_logs, reconciled, name, verb, state):
        project, vm, mine, stray = PROJECTS[name]
        _there(fake_shell, vm, state)
        _libvirt_has(fake_shell, stray)
        _boxman(tmp_path, monkeypatch, project, verb, cache=_cache_with(stray))
        assert reconciled == [{stray: "skipped", mine: "created"}]
        (reported,) = [line for line in _said(captured_logs) if stray in line]
        cluster, network = "c2", stray.split("__clstr__")[-1]
        provider = "virtualbox" if network == "lab" else "docker-compose"
        assert reported.startswith(
            f"network {stray} is no longer one of the project's libvirt "
            f"networks ({cluster}'s {network} is declared for {provider}, "
            f"which makes no libvirt network) but is still defined "
            f"(bridge virbr1).")
        assert reported.endswith("Remove it with `boxman up --prune-networks`.")
        # it is not made again, and has no isolation rules put back
        assert _changes(fake_shell) == _made(mine)

    @pytest.mark.parametrize("name", STRAYS)
    def test_is_removed_by_prune_networks_and_not_made_again(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, reconciled, name):
        project, vm, mine, stray = PROJECTS[name]
        _there(fake_shell, vm, "running")
        _libvirt_has(fake_shell, stray)
        cache = _boxman(tmp_path, monkeypatch, project, "up", "--prune-networks",
                        cache=_cache_with(stray))
        assert reconciled == [{stray: "removed", mine: "created"}]
        assert _changes(fake_shell) == [
            f"net-destroy {stray}", f"net-autostart {stray} --disable",
            f"net-undefine {stray}", *_made(mine)]
        assert stray not in json.loads(cache.read_text())["pairs"]["networks"]
