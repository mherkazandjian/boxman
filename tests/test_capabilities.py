"""
What a provider can do beyond bringing a cluster up and down
(``ProviderSpec.capabilities``), and the sub-commands that need it
(``Verb.capability``).

A sub-command that needs what no selected cluster's provider has is refused:
one line, exit 2, before any command runs. A refusal is tested with no
answer given to the fake shell, so a command run before it fails the test.
On a project where some clusters have it, the sub-command goes on, says one
line for each cluster it leaves out, and acts on the rest: a VM cluster
left out gives the handler none of its VMs. When every VM ``--vms`` names
is in a cluster left out, nothing would be acted on, and that is refused.
"""

from __future__ import annotations

import dataclasses
import logging
import sys
from typing import NamedTuple

import pytest

from boxman.manager import BoxmanManager
from boxman.providers import CAPABILITIES, PROVIDERS
from boxman.scripts import cli_parser
from boxman.scripts.app import VERBS
from conftest import _run_cli
from test_cli_setup_order import _every_sub_command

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
_BOXES = """\
  NAME:
    provider: docker-compose
    workdir: {ws}/NAME
    boxes:
      web:
        image: debian:12
"""
_HEAD = "project: pairs\nworkspace:\n  path: {ws}\n"
_LIBVIRT_BLOCK = "provider:\n  libvirt:\n    use_sudo: false\n"

LIBVIRT = _HEAD + _LIBVIRT_BLOCK + "clusters:\n" + _VMS.replace("UNITS", "vms")
VIRTUALBOX = LIBVIRT.replace("  libvirt:\n", "  virtualbox:\n")
#: no ``provider:`` section: boxman builds a libvirt session for it as well
COMPOSE = "version: '2.0'\n" + _HEAD + "clusters:\n" + _BOXES.replace("NAME", "c1")
#: its provider named at the top: the docker-compose session is the only one
COMPOSE_NAMED = COMPOSE.replace("clusters:\n", "provider:\n  docker-compose: {}\nclusters:\n")
#: libvirt's c1 and VirtualBox's c2, with one VM each
TWO_VM_PROVIDERS = (LIBVIRT.replace("clusters:\n", "  virtualbox: {}\nclusters:\n")
                    + _VMS.replace("UNITS", "vms").replace("c1", "c2").replace(
                        "  c2:\n", "  c2:\n    provider: virtualbox\n"))
#: the same, and VirtualBox's c3 with one VM
THREE_VM_CLUSTERS = TWO_VM_PROVIDERS + _VMS.replace("UNITS", "vms").replace(
    "c1", "c3").replace("  c3:\n", "  c3:\n    provider: virtualbox\n")
#: libvirt's c1 with one VM, docker-compose's c2 with one box
MIXED = ("version: '2.0'\n" + _HEAD + _LIBVIRT_BLOCK + "clusters:\n"
         + _VMS.replace("UNITS", "boxes") + _BOXES.replace("NAME", "c2"))


class Row(NamedTuple):
    typed: str          # the sub-command as it is typed
    handler: str
    capability: str
    argv: tuple[str, ...] = ()      # the arguments it cannot do without
    flags: tuple[str, ...] = ("--vms",)     # those it has to select with


ROWS = [
    Row("update", "update", "update", flags=()),
    Row("snapshot take", "snapshot_take", "snapshots", flags=("--vms", "--cluster")),
    Row("snapshot list", "snapshot_list", "snapshots"),
    Row("snapshot restore", "snapshot_restore", "snapshots", flags=("--vms", "--cluster")),
    Row("restore", "snapshot_restore", "snapshots", flags=()),
    Row("snapshot delete", "snapshot_delete", "snapshots", flags=("--vms", "--cluster")),
    Row("snapshot log", "snapshot_log", "snapshot-chains"),
    Row("snapshot collapse", "snapshot_collapse", "snapshot-chains", ("--to", "s1")),
    Row("snapshot prune", "snapshot_prune", "snapshot-chains", flags=("--vms", "--cluster")),
    Row("storage df", "storage_df", "storage"),
    Row("storage trim", "storage_trim", "storage"),
    Row("storage compact", "storage_compact", "storage"),
    Row("storage optimize", "storage_optimize", "storage"),
    Row("storage compress-snapshots", "storage_compress_snapshots", "storage"),
    Row("control finish-install", "finish_install", "install-media",
        flags=("--vms", "--cluster")),
]
#: pxe-boot selects by the one domain it is given, not by --cluster: its
#: own tests are TestPxeBoot's
PXE_BOOT = Row("pxe-boot", "pxe_boot", "install-media",
               ("--vm", "bprj__pairs__bprj_c1_vm01"), flags=())
#: the rows docker-compose cannot do
NOT_COMPOSE = [row for row in ROWS if row.capability != "snapshots"]
#: the rows that take ``--vms``
WITH_VMS = [row for row in ROWS if "--vms" in row.flags]


def _ids(rows):
    return [row.typed.replace(" ", "-") for row in rows]


def _boxman(tmp_path, monkeypatch, project: str, row: Row, *more: str) -> int:
    """Run *row*'s sub-command on *project* and return the exit status."""
    conf, app_conf = tmp_path / "conf.yml", tmp_path / "boxman.yml"
    conf.write_text(project.replace("{ws}", str(tmp_path / "ws")))
    app_conf.write_text("runtime: local\n")
    monkeypatch.chdir(tmp_path)
    return _run_cli(["--conf", str(conf), "--boxman-conf", str(app_conf),
                     *row.typed.split(), *row.argv, *more])


def _said(captured_logs, level: int) -> list[str]:
    return [record.getMessage() for record in captured_logs.records
            if record.levelno == level]


@pytest.fixture
def handled(monkeypatch) -> list[str]:
    """The handlers that were reached, each replaced by one that only notes
    that it was, and its own checks of the config and the arguments
    (``Verb.precheck``) left out with it: what a handler does once reached
    is not the subject."""
    reached: list[str] = []
    for handler in {row.handler for row in [*ROWS, PXE_BOOT]}:
        monkeypatch.setattr(
            BoxmanManager, handler,
            lambda self, args, _name=handler: reached.append(_name))
        monkeypatch.setitem(VERBS, handler, dataclasses.replace(
            VERBS[handler], precheck=None))
    return reached


class TestTheFacts:

    def test_the_capabilities_there_are(self):
        assert CAPABILITIES == {"snapshots", "snapshot-chains", "networks",
                                "update", "storage", "images", "install-media",
                                "units"}

    def test_what_each_provider_has(self):
        assert {name: spec.capabilities for name, spec in PROVIDERS.items()} == {
            "libvirt": CAPABILITIES,
            "virtualbox": frozenset(),
            "docker-compose": frozenset({"snapshots"}),
        }

    @pytest.mark.parametrize("name", sorted(PROVIDERS))
    def test_a_spec_names_only_capabilities_there_are(self, name):
        capabilities = PROVIDERS[name].capabilities
        assert isinstance(capabilities, frozenset)
        assert capabilities <= CAPABILITIES

    def test_the_verbs_that_need_one_and_no_other(self):
        """A row of the verb table not named here needs none."""
        assert {name: verb.capability for name, verb in VERBS.items()
                if verb.capability is not None} == {
            row.handler: row.capability for row in [*ROWS, PXE_BOOT]}

    @pytest.mark.parametrize("name", sorted(VERBS))
    def test_a_verb_needs_a_capability_there_is_or_none(self, name):
        assert VERBS[name].capability in CAPABILITIES | {None}


class TestTheSubCommandAsTyped:
    """The message names the sub-command by the words the parser took it by
    (``command``, then ``subcommand``): two of them set one handler."""

    @pytest.mark.parametrize("case", _every_sub_command(),
                             ids=lambda case: case.name.replace(" ", "-"))
    def test_the_parser_keeps_its_words(self, monkeypatch, case):
        monkeypatch.setattr(sys, "argv", ["boxman"])
        args, _more = cli_parser.parse_args().parse_known_args(list(case.argv))
        typed = [args.command, getattr(args, "subcommand", None)]
        assert " ".join(word for word in typed if word) == case.name


class TestNoSelectedClusterHasIt:

    @pytest.mark.parametrize("project", [COMPOSE, COMPOSE_NAMED],
                             ids=["no-provider-section", "provider-named"])
    @pytest.mark.parametrize("row", NOT_COMPOSE, ids=_ids(NOT_COMPOSE))
    def test_docker_compose_is_refused_before_any_command(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project, row):
        assert _boxman(tmp_path, monkeypatch, project, row) == 2
        assert _said(captured_logs, logging.ERROR) == [
            f"'{row.typed}' needs {row.capability}, which no selected "
            f"cluster has (c1: docker-compose)"]
        assert _said(captured_logs, logging.WARNING) == []
        assert fake_shell.calls == []

    @pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
    def test_virtualbox_is_refused_before_any_command(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, row):
        """``update`` used to define a libvirt pool first."""
        assert _boxman(tmp_path, monkeypatch, VIRTUALBOX, row) == 2
        assert _said(captured_logs, logging.ERROR) == [
            f"'{row.typed}' needs {row.capability}, which no selected "
            f"cluster has (c1: virtualbox)"]
        assert fake_shell.calls == []

    def test_the_cluster_named_is_the_one_selected(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        row = next(row for row in ROWS if row.typed == "snapshot prune")
        assert _boxman(tmp_path, monkeypatch, MIXED, row, "--cluster", "c2") == 2
        assert _said(captured_logs, logging.ERROR) == [
            "'snapshot prune' needs snapshot-chains, which no selected "
            "cluster has (c2: docker-compose)"]
        assert fake_shell.calls == []

    def test_every_cluster_selected_is_named(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        two = COMPOSE + _BOXES.replace("NAME", "c2")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, two, row) == 2
        assert _said(captured_logs, logging.ERROR) == [
            "'storage df' needs storage, which no selected cluster has "
            "(c1: docker-compose, c2: docker-compose)"]

    def test_a_cluster_the_project_has_not_is_the_handlers_to_refuse(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        row = next(row for row in ROWS if row.typed == "snapshot prune")
        assert _boxman(tmp_path, monkeypatch, COMPOSE, row, "--cluster", "nope") == 2
        (said,) = _said(captured_logs, logging.ERROR)
        assert "cluster 'nope' not found in config" in said


class TestAVMClusterWithoutItBesideOneThatHasIt:
    """libvirt's c1 and VirtualBox's c2. c2 is left out, with one warning,
    and the handler acts on c1."""

    @pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
    def test_it_is_left_out_and_said_to_be(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row) == 0
        assert handled == [row.handler]
        # snapshot log lets no line of the log through
        warned = [] if row.typed == "snapshot log" else [
            f"'{row.typed}' needs {row.capability}, which c2 (virtualbox) "
            f"does not have: skipped"]
        assert _said(captured_logs, logging.WARNING) == warned
        assert _said(captured_logs, logging.ERROR) == []
        assert fake_shell.calls == []

    def test_the_handler_works_on_the_vm_of_the_one_that_has_it_alone(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """The real handler, given no flag: every command it runs is for
        the VM of c1. VirtualBox's session, whose every operation is a
        stub that refuses, is never asked."""
        fake_shell.on("virsh", "snapshot-list")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row) == 0
        assert [call.argv[-3:] for call in fake_shell.calls] == [
            ["snapshot-list", "bprj__pairs__bprj_c1_vm01", "--name"]] * 2
        assert _said(captured_logs, logging.WARNING) == [
            "'storage df' needs storage, which c2 (virtualbox) does not "
            "have: skipped"]

    def test_each_cluster_without_it_is_named(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, THREE_VM_CLUSTERS, row) == 0
        assert handled == ["storage_df"]
        assert _said(captured_logs, logging.WARNING) == [
            f"'storage df' needs storage, which {name} (virtualbox) does "
            f"not have: skipped" for name in ("c2", "c3")]

    @pytest.mark.parametrize("row", WITH_VMS, ids=_ids(WITH_VMS))
    def test_with_the_vms_of_the_other_named_it_is_left_out_and_said_to_be(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--vms", "c1_vm01") == 0
        assert handled == [row.handler]
        # snapshot log lets no line of the log through
        warned = [] if row.typed == "snapshot log" else [
            f"'{row.typed}' needs {row.capability}, which c2 (virtualbox) "
            f"does not have: skipped"]
        assert _said(captured_logs, logging.WARNING) == warned
        assert fake_shell.calls == []

    def test_with_the_vms_of_the_other_named_the_handler_works_on_them_alone(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """The real handler: every command it runs is for the VM of c1,
        where without ``--vms`` it ran them for the VM of c2 as well."""
        fake_shell.on("virsh", "snapshot-list")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--vms", "c1_vm01") == 0
        assert [call.argv[-3:] for call in fake_shell.calls] == [
            ["snapshot-list", "bprj__pairs__bprj_c1_vm01", "--name"]] * 2
        assert _said(captured_logs, logging.WARNING) == [
            "'storage df' needs storage, which c2 (virtualbox) does not "
            "have: skipped"]

    def test_with_its_own_vm_named_it_is_refused(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """Nothing would be acted on: every VM named is in a cluster left
        out."""
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--vms", "c2_vm01") == 2
        assert _said(captured_logs, logging.ERROR) == [
            "'storage df' needs storage, which no selected cluster has "
            "(c2: virtualbox)"]
        assert fake_shell.calls == []

    def test_with_a_vm_of_each_named_the_other_is_left_out(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """The real handler: the VM of c2 that --vms names is left out
        with its cluster."""
        fake_shell.on("virsh", "snapshot-list")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--vms", "c1_vm01,c2_vm01") == 0
        assert [call.argv[-3:] for call in fake_shell.calls] == [
            ["snapshot-list", "bprj__pairs__bprj_c1_vm01", "--name"]] * 2
        assert _said(captured_logs, logging.WARNING) == [
            "'storage df' needs storage, which c2 (virtualbox) does not "
            "have: skipped"]

    @pytest.mark.parametrize("row", [row for row in ROWS if "--cluster" in row.flags],
                             ids=_ids([row for row in ROWS if "--cluster" in row.flags]))
    def test_with_it_named_by_cluster_it_is_refused(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, row):
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--cluster", "c2") == 2
        assert _said(captured_logs, logging.ERROR) == [
            f"'{row.typed}' needs {row.capability}, which no selected "
            f"cluster has (c2: virtualbox)"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("row", [row for row in ROWS if "--cluster" in row.flags],
                             ids=_ids([row for row in ROWS if "--cluster" in row.flags]))
    def test_with_the_other_cluster_named_nothing_is_said_of_it(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS, row,
                       "--cluster", "c1") == 0
        assert handled == [row.handler]
        assert _said(captured_logs, logging.WARNING) == []
        assert fake_shell.calls == []


class TestTwoVMClustersWithoutItBesideOneThatHasIt:
    """libvirt's c1, and VirtualBox's c2 and c3. Of the two without it, one
    can be among the handler's VMs while the other is left out."""

    @pytest.mark.parametrize("row", WITH_VMS, ids=_ids(WITH_VMS))
    def test_the_one_whose_vm_is_named_is_refused_and_no_other_is_named(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, row):
        """Only c2's VM is named: nothing would be acted on. c3, whose VM
        is not named, is not in the line."""
        assert _boxman(tmp_path, monkeypatch, THREE_VM_CLUSTERS, row,
                       "--vms", "c2_vm01") == 2
        assert _said(captured_logs, logging.ERROR) == [
            f"'{row.typed}' needs {row.capability}, which no selected "
            f"cluster has (c2: virtualbox)"]
        assert _said(captured_logs, logging.WARNING) == []
        assert fake_shell.calls == []

    @pytest.mark.parametrize("row", WITH_VMS, ids=_ids(WITH_VMS))
    def test_with_the_vm_of_the_one_that_has_it_named_each_other_is_said_once(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, THREE_VM_CLUSTERS, row,
                       "--vms", "c1_vm01") == 0
        assert handled == [row.handler]
        # snapshot log lets no line of the log through
        warned = [] if row.typed == "snapshot log" else [
            f"'{row.typed}' needs {row.capability}, which {name} (virtualbox) "
            f"does not have: skipped" for name in ("c2", "c3")]
        assert _said(captured_logs, logging.WARNING) == warned
        assert fake_shell.calls == []

    def test_with_the_vm_of_the_one_that_has_it_named_the_handler_works_on_it_alone(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """The real handler: every command it runs is for the VM of c1."""
        fake_shell.on("virsh", "snapshot-list")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, THREE_VM_CLUSTERS, row,
                       "--vms", "c1_vm01") == 0
        assert [call.argv[-3:] for call in fake_shell.calls] == [
            ["snapshot-list", "bprj__pairs__bprj_c1_vm01", "--name"]] * 2
        assert len(_said(captured_logs, logging.WARNING)) == 2


class TestSomeSelectedClusterHasIt:

    @pytest.mark.parametrize("row", [row for row in NOT_COMPOSE
                                     if row.typed != "snapshot log"],
                             ids=_ids([row for row in NOT_COMPOSE
                                       if row.typed != "snapshot log"]))
    def test_a_mixed_project_goes_on_and_says_which_cluster_is_left_out(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, MIXED, row) == 0
        assert handled == [row.handler]
        assert _said(captured_logs, logging.WARNING) == [
            f"'{row.typed}' needs {row.capability}, which c2 "
            f"(docker-compose) does not have: skipped"]
        assert fake_shell.calls == []

    def test_snapshot_log_silences_that_line_with_the_rest_of_the_log(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        """Its output is the tree, or one JSON document, on the stream the
        log is written to: it lets no line of the log through."""
        row = next(row for row in ROWS if row.typed == "snapshot log")
        assert _boxman(tmp_path, monkeypatch, MIXED, row) == 0
        assert handled == ["snapshot_log"]
        assert _said(captured_logs, logging.WARNING) == []

    def test_the_cluster_named_has_it_and_nothing_is_said_of_the_other(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        row = next(row for row in ROWS if row.typed == "snapshot prune")
        assert _boxman(tmp_path, monkeypatch, MIXED, row, "--cluster", "c1") == 0
        assert handled == ["snapshot_prune"]
        assert _said(captured_logs, logging.WARNING) == []

    @pytest.mark.parametrize("row", [row for row in ROWS if row not in NOT_COMPOSE],
                             ids=_ids([row for row in ROWS if row not in NOT_COMPOSE]))
    @pytest.mark.parametrize("project", [COMPOSE, COMPOSE_NAMED, MIXED],
                             ids=["no-provider-section", "provider-named", "mixed"])
    def test_docker_compose_has_snapshots(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled,
            project, row):
        assert _boxman(tmp_path, monkeypatch, project, row) == 0
        assert handled == [row.handler]
        assert _said(captured_logs, logging.WARNING) == []

    @pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
    def test_libvirt_has_them_all(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled, row):
        assert _boxman(tmp_path, monkeypatch, LIBVIRT, row) == 0
        assert handled == [row.handler]
        assert _said(captured_logs, logging.WARNING) == []
        assert fake_shell.calls == []

    def test_the_handler_keeps_to_the_cluster_that_has_it(
            self, tmp_path, monkeypatch, fake_shell, captured_logs):
        """The real handler, on the mixed project: every command it runs
        is for the VM of c1, none for the box of c2."""
        fake_shell.on("virsh", "snapshot-list")
        row = next(row for row in ROWS if row.typed == "storage df")
        assert _boxman(tmp_path, monkeypatch, MIXED, row) == 0
        assert [call.argv[-3:] for call in fake_shell.calls] == [
            ["snapshot-list", "bprj__pairs__bprj_c1_vm01", "--name"]] * 2
        assert _said(captured_logs, logging.WARNING) == [
            "'storage df' needs storage, which c2 (docker-compose) does "
            "not have: skipped"]


class TestPxeBoot:
    """``pxe-boot --vm`` is given one domain, so it selects one cluster: the
    one the config has that domain in, or for a domain it does not have,
    the VM clusters, whose session it is reached with."""

    @pytest.mark.parametrize("project", [COMPOSE, COMPOSE_NAMED],
                             ids=["no-provider-section", "provider-named"])
    def test_docker_compose_is_refused_before_any_command(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, project):
        """It ended in a traceback: an XMLSyntaxError after a virsh dumpxml,
        or an AttributeError when the docker-compose session was the
        default one."""
        assert _boxman(tmp_path, monkeypatch, project, PXE_BOOT) == 2
        assert _said(captured_logs, logging.ERROR) == [
            "'pxe-boot' needs install-media, which no selected cluster has "
            "(c1: docker-compose)"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("domain", ["bprj__pairs__bprj_c1_vm01", "pxe-test01"],
                             ids=["its-vm", "a-domain-it-does-not-name"])
    def test_virtualbox_is_refused_before_any_command(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, domain):
        assert _boxman(tmp_path, monkeypatch, VIRTUALBOX,
                       PXE_BOOT._replace(argv=("--vm", domain))) == 2
        assert _said(captured_logs, logging.ERROR) == [
            "'pxe-boot' needs install-media, which no selected cluster has "
            "(c1: virtualbox)"]
        assert fake_shell.calls == []

    def test_a_vm_of_a_virtualbox_cluster_is_refused(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        assert _boxman(tmp_path, monkeypatch, TWO_VM_PROVIDERS,
                       PXE_BOOT._replace(argv=("--vm", "bprj__pairs__bprj_c2_vm01"))) == 2
        assert handled == []
        assert _said(captured_logs, logging.ERROR) == [
            "'pxe-boot' needs install-media, which no selected cluster has "
            "(c2: virtualbox)"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize("project", [MIXED, TWO_VM_PROVIDERS],
                             ids=["mixed", "beside-virtualbox"])
    def test_a_libvirt_vm_beside_another_cluster_nothing_is_said_of_it(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled,
            project):
        assert _boxman(tmp_path, monkeypatch, project, PXE_BOOT) == 0
        assert handled == ["pxe_boot"]
        assert _said(captured_logs, logging.WARNING) == []

    def test_a_domain_the_config_does_not_name_is_a_vm_clusters(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        """On a mixed project the docker-compose cluster is not selected:
        no domain of it is reached through a VM cluster's session."""
        assert _boxman(tmp_path, monkeypatch, MIXED,
                       PXE_BOOT._replace(argv=("--vm", "pxe-test01"))) == 0
        assert handled == ["pxe_boot"]
        assert _said(captured_logs, logging.WARNING) == []

    def test_libvirt_has_it(
            self, tmp_path, monkeypatch, fake_shell, captured_logs, handled):
        assert _boxman(tmp_path, monkeypatch, LIBVIRT, PXE_BOOT) == 0
        assert handled == ["pxe_boot"]
        assert _said(captured_logs, logging.WARNING) == []
        assert fake_shell.calls == []
