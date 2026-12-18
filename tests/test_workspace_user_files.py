"""
Workspace files and the user's own files, through ``main()``.

The host is a fake whose domains and networks are kept in a file under a lock
(the workers boxman forks share it): ``virt-clone`` and ``net-define`` add,
``undefine`` and ``net-undefine`` remove, ``start`` runs a domain,
``ssh-keygen`` writes a key pair of its own and ``ssh-copy-id`` adds its
public half to the VM, whose login then works with that pair only. Every verb
runs to its end. Every file is a real one under ``tmp_path``, and an env file
is really sourced by bash.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from conftest import _run_cli
from fakes.shell import Answer

TEMPLATE = "some-template"
PROJECT = "ufp"
DOMAIN = f"bprj__{PROJECT}__bprj_c1_vm01"
NETWORK = f"bprj__{PROJECT}__bprj__clstr__c1__clstr__mgmt"
DEFINITION = "<domain type='kvm'><name>t</name><devices></devices></domain>\n"
IFADDR = (" Name       MAC address          Protocol     Address\n"
          "-------------------------------------------------------\n"
          " vnet0      52:54:00:aa:bb:cc    ipv4         10.77.0.10/24\n")
#: what boxman sets for a conf, once per process: each run below is a
#: process of its own, so it starts without them
CONF_VARS = ("BOXMAN_CONF_DIR", "BOXMAN_CONF_FILE",
             "BOXMAN_OWN_CONF_DIR", "BOXMAN_OWN_CONF_FILE")
DOMAIN_VERBS = ("domstate", "dominfo", "domuuid", "dumpxml", "domblklist",
                "domiflist", "snapshot-list", "domifaddr", "start", "destroy",
                "undefine", "shutdown")
NETWORK_VERBS = ("net-info", "net-dumpxml", "net-destroy", "net-undefine",
                 "net-start", "net-autostart")
MINE = "# mine\nexport MINE=1\n"


class Host:
    """The fake host's domains and networks, in *path*; the public keys the
    VM authorizes (``ssh-copy-id``), and a login that works with *key* only
    while the VM authorizes its public half."""

    def __init__(self, path: Path, key: Path) -> None:
        self.path, self.key = str(path), key
        self.save({"domains": {}, "networks": [], "authorized": []})

    def trusts_the_pair(self) -> bool:
        pub = self.key.with_name(self.key.name + ".pub")
        return pub.is_file() and pub.read_text().strip() in self.state()["authorized"]

    def state(self) -> dict:
        with open(self.path) as f:
            return json.load(f)

    def save(self, state: dict) -> None:
        with open(self.path, "w") as f:
            json.dump(state, f)

    def run_the_vm(self) -> None:
        """The project's VM defined and running, its network there."""
        s = self.state()
        s["domains"][DOMAIN] = "running"
        if NETWORK not in s["networks"]:
            s["networks"].append(NETWORK)
        self.save(s)

    def answer(self, call):
        if any(command[:1] == ["source"] for command in call.simple):
            # source_env_file()'s `bash -c`, really run (a call from here
            # goes to the real subprocess.run): a file's values are bash's
            done = subprocess.run(shlex.split(call.command),
                                  capture_output=True, text=True,
                                  env=call.kwargs.get("env"))
            return Answer(stdout=done.stdout, stderr=done.stderr,
                          code=done.returncode)
        with open(self.path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._answer(call.argv, self.state())

    def _answer(self, argv, s):
        progs = [os.path.basename(a) for a in argv[:2]]
        if progs[0] == "ssh-keygen" and "-f" in argv:
            key = Path(argv[argv.index("-f") + 1])
            key.write_text("a private key\n")
            # each pair a key of its own, as ssh-keygen makes them
            key.with_name(key.name + ".pub").write_text(
                f"ssh-ed25519 AAAAC3Nza{os.urandom(6).hex()} boxman\n")
            return None
        if progs[0] == "sshpass" and "ssh-copy-id" in argv:
            s["authorized"].append(
                Path(argv[argv.index("-i") + 1]).read_text().strip())
            self.save(s)
            return None
        if progs[0] == "ssh" and argv[-1] == "hostname":
            if not self.trusts_the_pair():
                return Answer(stderr="Permission denied (publickey).\n",
                              code=255)
            return "vm01\n"
        if "virt-clone" in progs:
            # its flags come as --name=<name>
            name = next(a.split("=", 1)[1] for a in argv
                        if a.startswith("--name="))
            s["domains"][name] = "shut off"
            self.save(s)
            return None
        if progs[0] != "virsh":
            return None
        words = [w for w in argv[1:] if not w.startswith("-")
                 and w != "qemu:///system"]
        sub = words[0] if words else ""
        if sub == "list":
            rows = [(TEMPLATE, "shut off"), *s["domains"].items()]
            if "--uuid" in argv:
                return "".join(f"{i:08d}-1111-1111-1111-111111111111 {n}\n"
                               for i, (n, _) in enumerate(rows))
            if "--name" in argv:
                return "".join(f"{n}\n" for n, _ in rows)
            return (" Id   Name   State\n---------------------\n"
                    + "".join(f" {i if st == 'running' else '-'}   {n}   {st}\n"
                              for i, (n, st) in enumerate(rows, 1)))
        if sub == "net-list":
            return "".join(f"{n}\n" for n in s["networks"])
        target = next((w for w in words[1:]
                       if w.startswith("bprj__") or w == TEMPLATE), None)
        if target == TEMPLATE:
            return {"domstate": "shut off\n", "dumpxml": DEFINITION}.get(sub)
        if sub == "net-define":
            xml = next((w for w in words[1:] if w.endswith("_net_define.xml")), "")
            name = os.path.basename(xml)[:-len("_net_define.xml")]
            if name and name not in s["networks"]:
                s["networks"].append(name)
                self.save(s)
            return None
        if sub in DOMAIN_VERBS and target:
            return self._domain(sub, target, s)
        if sub in NETWORK_VERBS and target:
            if target not in s["networks"]:
                return Answer(stderr=f"error: no network '{target}'\n", code=1)
            if sub == "net-undefine":
                s["networks"].remove(target)
                self.save(s)
            elif sub == "net-dumpxml":
                return f"<network><name>{target}</name></network>\n"
        return None

    def _domain(self, sub, target, s):
        if target not in s["domains"]:
            return Answer(stderr=f"error: no domain '{target}'\n", code=1)
        if sub == "undefine":
            del s["domains"][target]
        elif sub == "start":
            s["domains"][target] = "running"
        elif sub in ("destroy", "shutdown"):
            s["domains"][target] = "shut off"
        elif sub == "domstate":
            return s["domains"][target] + "\n"
        elif sub == "dumpxml":
            return DEFINITION
        elif sub == "domifaddr":
            return IFADDR if s["domains"][target] == "running" else ""
        self.save(s)
        return None


CONF = """\
project: {project}
workspace:
  path: {ws}
{workspace}
provider:
  libvirt:
    use_sudo: false
clusters:
  c1:
    workdir: {ws}/c1
    base_image: {template}
    admin_user: admin
    admin_pass: secret
    admin_key_name: id_ed25519_boxman
    ssh_config: ssh_config
    files:
      extra.txt: |
        from conf
    networks:
      mgmt:
        network: 10.77.0.0/24
    vms:
      vm01:
        hostname: vm01
        network_adapters:
          - name: adapter_1
            network_source: mgmt
tasks:
  show:
    description: the task's environment
    command: "true"
"""


class Project:
    """A one-VM project under *tmp*: its workspace ``ws/``, a folder of the
    user's ``user/``, and boxman run on it as a process of its own."""

    def __init__(self, tmp: Path, host: Host, fake_shell) -> None:
        self.tmp, self.host, self.shell = tmp, host, fake_shell
        self.ws, self.user = tmp / "ws", tmp / "user"
        self.user.mkdir()
        self.conf = tmp / "conf.yml"
        self.write()

    def write(self, workspace: str = "") -> None:
        """The conf, with *workspace*'s lines (YAML, two-space indented)
        added to its ``workspace:``."""
        self.conf.write_text(CONF.format(project=PROJECT, ws=self.ws,
                                         workspace=workspace.rstrip("\n"),
                                         template=TEMPLATE))

    def cli(self, *argv: str) -> int:
        for name in CONF_VARS:
            os.environ.pop(name, None)
        return _run_cli(["--boxman-conf", str(self.tmp / "boxman.yml"),
                         "--conf", str(self.conf), *argv])

    def provisioned(self) -> None:
        """Provisioned, as far as the fake host goes, then its VM running."""
        self.cli("provision")
        self.host.run_the_vm()

    def task_env(self, *argv: str) -> dict[str, str]:
        """The environment ``run show`` (with *argv*) gives its command."""
        self.shell.calls.clear()
        assert self.cli("run", "show", *argv) == 0
        [call] = [c for c in self.shell.calls if c.command == "true"]
        return call.kwargs["env"]


@pytest.fixture
def project(tmp_path, monkeypatch, fake_shell):
    for name in CONF_VARS:
        # recorded as unset, so what boxman sets is undone after the test
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    monkeypatch.chdir(tmp_path)
    host = Host(tmp_path / "host.json", tmp_path / "ws" / "id_ed25519_boxman")
    fake_shell.on(when=lambda call: True, does=host.answer)
    (tmp_path / "boxman.yml").write_text("runtime: local\n")
    return Project(tmp_path, host, fake_shell)


def _warnings(captured_logs) -> list[str]:
    return [r.getMessage() for r in captured_logs.records
            if r.levelno == logging.WARNING]


# ---------------------------------------------------------------------------
# the env file and ansible config are kept by key, whatever their names
# ---------------------------------------------------------------------------

class TestKeptByKey:

    def test_a_custom_named_env_file_and_ansible_config_are_kept(
            self, project, captured_logs):
        """``env_file: my.env`` and ``ansible_config: my.cfg`` are kept as
        ``env.sh`` and ``ansible.cfg`` always were."""
        env, cfg = project.user / "my.env", project.user / "my.cfg"
        project.write(f"  env_file: {env}\n  ansible_config: {cfg}\n")
        env.write_text(MINE)
        cfg.write_text("[defaults]\nforks = 3\n")

        assert project.cli("provision") == 0

        assert env.read_text() == MINE
        assert cfg.read_text() == "[defaults]\nforks = 3\n"
        warnings = _warnings(captured_logs)
        assert f"my.env already exists, skipping: {env}" in warnings
        assert f"my.cfg already exists, skipping: {cfg}" in warnings

    def test_a_declared_file_named_env_sh_is_written(self, project):
        """With ``env_file: my.env``, a ``workspace.files`` entry and a
        cluster ``files`` entry named ``env.sh`` are files like any other:
        written from the conf."""
        env = project.user / "my.env"
        project.write(f"  env_file: {env}\n  files:\n"
                      f"    env.sh: |\n      from conf\n")
        text = project.conf.read_text().replace(
            "      extra.txt: |\n",
            "      ansible.cfg: |\n        from conf\n      extra.txt: |\n")
        project.conf.write_text(text)
        declared = (project.ws / "env.sh", project.ws / "c1" / "ansible.cfg")
        for path in declared:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(MINE)

        project.cli("provision")

        for path in declared:
            assert path.read_text() == "from conf\n"


# ---------------------------------------------------------------------------
# workspace.extra_env_files: the user's own, never written or removed
# ---------------------------------------------------------------------------

def _errors(captured_logs) -> list[str]:
    return [r.getMessage() for r in captured_logs.records
            if r.levelno >= logging.ERROR]


#: verb -> (from a provisioned project with its VM running, its exit code)
VERBS = {
    "provision": (False, 0),
    "up": (True, 0),
    "update -y": (True, 0),
    "deprovision --cleanup": (True, 0),
    "destroy -y": (True, 0),
}


class TestExtraEnvFiles:

    @pytest.mark.parametrize("verb", list(VERBS))
    def test_survives_every_verb(self, project, captured_logs, verb):
        """One in the workspace (relative), one in a folder of the user's:
        byte for byte as they were."""
        outside = project.user / "mine.env"
        project.write(f"  extra_env_files: [inside.env, {outside}]\n")
        provisioned, code = VERBS[verb]
        if provisioned:
            project.provisioned()
        inside = project.ws / "inside.env"
        inside.parent.mkdir(parents=True, exist_ok=True)
        for path in (inside, outside):
            path.write_text(MINE)
        captured_logs.clear()

        assert project.cli(*verb.split()) == code

        assert inside.read_text() == MINE
        assert outside.read_text() == MINE
        if verb == "destroy -y":
            assert _warnings(captured_logs)[-1] == (
                f"left {inside} in place: workspace.extra_env_files names "
                f"it; the directories on the way to it stay too")
            assert sorted(os.listdir(project.ws)) == ["inside.env"]

    def test_values_reach_a_run_task(self, project):
        """After the env file, in order, each seeing what came before it;
        a conf key (``gateway_host``) wins over them."""
        second = project.user / "second.env"
        project.write(f"  extra_env_files: [first.env, {second}]\n"
                      f"  gateway_host: from-conf\n")
        project.provisioned()
        (project.ws / "first.env").write_text(
            'export GATEWAYHOST=from-first ANSIBLE_CONFIG=first.cfg ORDER=first\n'
            'export SEEN_SSH_CONFIG="$SSH_CONFIG"\n')
        second.write_text('export ORDER=second\n'
                          'export SEEN_ANSIBLE_CONFIG="$ANSIBLE_CONFIG"\n')

        env = project.task_env()

        assert env["GATEWAYHOST"] == "from-conf"      # the conf key wins
        assert env["ANSIBLE_CONFIG"] == "first.cfg"   # over the env file's
        assert env["SEEN_SSH_CONFIG"] == f"{project.ws}/ssh_config"  # seen
        assert env["ORDER"] == "second"
        assert env["SEEN_ANSIBLE_CONFIG"] == "first.cfg"

    @pytest.mark.parametrize("argv", [["run", "show"], ["ssh"]], ids=" ".join)
    def test_a_missing_one_ends_run_and_ssh(self, project, captured_logs,
                                            argv):
        project.write("  extra_env_files: [gone.env]\n")
        project.provisioned()
        project.shell.calls.clear()
        captured_logs.clear()

        assert project.cli(*argv) == 2

        assert _errors(captured_logs) == [
            f"workspace.extra_env_files: env file not found: "
            f"{project.ws / 'gone.env'}"]
        assert not [c for c in project.shell.calls
                    if c.command == "true" or c.argv[:1] == ["ssh"]]

    @pytest.mark.parametrize("value, shown", [
        ("mine.env", "'mine.env'"), ("[mine.env, 3]", "['mine.env', 3]"),
        ("{a: b}", "{'a': 'b'}")])
    def test_not_a_list_of_paths_is_refused(self, project, captured_logs,
                                            value, shown):
        project.write(f"  extra_env_files: {value}\n")

        assert project.cli("provision") == 2

        assert _errors(captured_logs) == [
            f"workspace.extra_env_files: expected a list of file paths, "
            f"got {shown}"]
        assert not project.ws.exists()
        assert project.shell.calls == []

    @pytest.mark.parametrize("listed", ["env.sh", "ansible.cfg",
                                        "inventory/01-hosts.yml",
                                        "c1/extra.txt"])
    def test_a_file_boxman_writes_is_refused(self, project, captured_logs,
                                             listed):
        project.write(f"  extra_env_files: [{listed}]\n")

        assert project.cli("provision") == 2

        assert _errors(captured_logs) == [
            f"workspace.extra_env_files: {project.ws / listed} is a file "
            f"boxman writes (a files: entry, or its env file, ansible.cfg or "
            f"inventory); list a file of your own"]
        assert project.shell.calls == []


COMPOSE = """\
version: '2.0'
project: ufc
workspace:
  path: {ws}
  extra_env_files: [mine.env]
clusters:
  web:
    provider: docker-compose
    boxes:
      app:
        image: alpine:3
"""


def test_a_compose_only_project_keeps_it_on_destroy(project, captured_logs):
    """No libvirt cluster, so no in-use scan: the workspace is walked for
    the user's file all the same."""
    project.conf.write_text(COMPOSE.format(ws=project.ws))
    assert project.cli("up") == 0
    mine = project.ws / "mine.env"
    mine.write_text(MINE)
    captured_logs.clear()

    assert project.cli("destroy", "-y") == 0

    assert mine.read_text() == MINE
    assert sorted(os.listdir(project.ws)) == ["mine.env"]
    assert _warnings(captured_logs)[-1] == (
        f"left {mine} in place: workspace.extra_env_files names it; the "
        f"directories on the way to it stay too")


# ---------------------------------------------------------------------------
# up on existing VMs writes the workspace files that are missing
# ---------------------------------------------------------------------------

class TestUpWritesWhatIsMissing:

    def _files(self, project):
        ws = project.ws
        return {"env file": ws / "env.sh", "ansible.cfg": ws / "ansible.cfg",
                "combined inventory": ws / "inventory" / "01-hosts.yml",
                "cluster inventory": ws / "c1" / "inventory" / "01-hosts.yml",
                "workspace files:": ws / "notes.txt",
                "cluster files:": ws / "c1" / "extra.txt"}

    @pytest.mark.parametrize("gone", [
        ("env file", "combined inventory", "cluster files:"),
        ("ansible.cfg", "cluster inventory", "workspace files:")],
        ids=lambda gone: "+".join(gone))
    def test_missing_ones_come_back_the_rest_untouched(
            self, project, captured_logs, gone):
        project.write("  files:\n    notes.txt: |\n      from conf\n")
        project.provisioned()
        files = self._files(project)
        written = {name: path.read_text() for name, path in files.items()}
        for name, path in files.items():
            if name in gone:
                path.unlink()
            else:
                path.write_text(MINE)
        sentinel = project.ws / ".boxman-runtime"     # provision's, not up's
        sentinel.unlink()
        captured_logs.clear()

        assert project.cli("up") == 0

        for name, path in files.items():
            assert path.read_text() == (written[name] if name in gone else MINE)
        assert not [w for w in _warnings(captured_logs) if "exists" in w]
        assert not sentinel.exists()

    def test_a_missing_key_pair_is_named_not_made(self, project,
                                                  captured_logs):
        project.provisioned()
        key = project.ws / "id_ed25519_boxman"
        key.unlink()
        captured_logs.clear()

        assert project.cli("up") == 0

        assert not key.exists()
        assert [w for w in _warnings(captured_logs) if "key pair" in w] == [
            f"the ssh key pair {key} is missing; restore it, or run 'boxman "
            f"update' to make a new one and add it to the VMs"]

    def test_one_it_cannot_write_is_named(self, project, captured_logs):
        """A missing file that cannot be written (its folder is now a file)
        is named; the other missing ones are written, and up goes on."""
        folder = project.user / "envs"
        env = folder / "my.env"
        project.write(f"  env_file: {env}\n")
        project.provisioned()
        env.unlink()
        folder.rmdir()
        folder.write_text("not a folder\n")
        inventory = project.ws / "inventory" / "01-hosts.yml"
        inventory.unlink()
        captured_logs.clear()

        assert project.cli("up") == 0

        assert inventory.is_file()
        assert f"could not write the missing file {env}: Not a directory" \
            in _warnings(captured_logs)

    def test_a_stopped_vm_brought_up_too(self, project):
        """Case 3's other branch: a VM that is not running."""
        project.provisioned()
        state = project.host.state()
        state["domains"][DOMAIN] = "shut off"
        project.host.save(state)
        (project.ws / "env.sh").unlink()

        assert project.cli("up") == 0

        assert (project.ws / "env.sh").is_file()

    def test_a_compose_only_project(self, project):
        project.conf.write_text(COMPOSE.format(ws=project.ws))
        assert project.cli("up") == 0
        env = project.ws / "env.sh"
        written = env.read_text()
        env.unlink()

        assert project.cli("up") == 0

        assert env.read_text() == written


# ---------------------------------------------------------------------------
# provision names what a kept env file holds that boxman would write otherwise
# ---------------------------------------------------------------------------

def _stale(captured_logs) -> list[str]:
    return [w for w in _warnings(captured_logs)
            if w.startswith("kept the env file")]


class TestAStaleKeptEnvFile:

    def test_a_config_change_since_it_was_written(self, project,
                                                  captured_logs):
        """A plain ``deprovision`` keeps the files; the conf changes; the
        next ``provision`` keeps the env file and says which values in it
        are old."""
        project.provisioned()
        assert project.cli("deprovision") == 0
        env = project.ws / "env.sh"
        written = env.read_text()
        project.write("  inventory: inv2\n")
        captured_logs.clear()

        project.cli("provision")

        assert env.read_text() == written
        assert _stale(captured_logs) == [
            f"kept the env file {env}, but it differs from what boxman would "
            f"write now in INVENTORY: delete it and run 'boxman up' to have "
            f"it written again"]

    def test_a_hand_written_one(self, project, captured_logs):
        env = project.ws / "env.sh"
        env.parent.mkdir(parents=True)
        env.write_text("export INVENTORY=inventory\nGATEWAYHOST=elsewhere\n")

        project.cli("provision")

        assert _stale(captured_logs) == [
            f"kept the env file {env}, but it differs from what boxman would "
            f"write now in SSH_CONFIG, GATEWAYHOST, ANSIBLE_CONFIG, "
            f"ANSIBLE_INVENTORY, ANSIBLE_SSH_ARGS: delete it and run 'boxman "
            f"up' to have it written again"]

    def test_none_for_one_as_boxman_wrote_it(self, project, captured_logs):
        project.provisioned()
        assert project.cli("deprovision") == 0
        captured_logs.clear()

        project.cli("provision")

        assert f"env.sh already exists, skipping: {project.ws / 'env.sh'}" \
            in _warnings(captured_logs)
        assert _stale(captured_logs) == []

    def test_none_from_up_on_existing_vms(self, project, captured_logs):
        project.provisioned()
        (project.ws / "env.sh").write_text("export GATEWAYHOST=elsewhere\n")
        captured_logs.clear()

        assert project.cli("up") == 0

        assert _stale(captured_logs) == []


def test_what_counts_as_a_value_in_an_env_file():
    from boxman.utils.env_loader import shell_assignments
    assert shell_assignments(
        'export A=1 B="two words"\n'
        'C=\'$NOT_EXPANDED\'  # a comment\n'
        'echo D=4\n'
        'export E=5; echo F=6\n'
        'A=last\n'
        'G="unterminated\n') == {
            "A": "last", "B": "two words", "C": "$NOT_EXPANDED", "E": "5"}


# ---------------------------------------------------------------------------
# ANSIBLE_SSH_ARGS follows a repointed ssh_config while it is boxman's own
# ---------------------------------------------------------------------------

class TestAnsibleSshArgs:

    @pytest.mark.parametrize("name", ["ssh_config", "other_ssh_config"])
    def test_follows_the_cluster_ssh_config(self, project, name):
        """The cluster's ``ssh_config:`` (a ``run`` in a one-cluster project
        is that cluster's): ansible's ``-F`` names the file ``SSH_CONFIG``
        does, not the env file's."""
        project.conf.write_text(project.conf.read_text().replace(
            "    ssh_config: ssh_config\n", f"    ssh_config: {name}\n"))
        project.provisioned()

        env = project.task_env()

        assert env["SSH_CONFIG"] == f"{project.ws / name}"
        assert env["ANSIBLE_SSH_ARGS"] == f"-F {project.ws / name}"

    def test_one_set_in_an_extra_env_file_is_left_alone(self, project):
        project.write("  extra_env_files: [mine.env]\n")
        project.provisioned()
        (project.ws / "mine.env").write_text(
            'export ANSIBLE_SSH_ARGS="-F ssh_config -o ForwardAgent=yes"\n')

        env = project.task_env()

        assert env["SSH_CONFIG"] == f"{project.ws / 'ssh_config'}"
        assert env["ANSIBLE_SSH_ARGS"] == "-F ssh_config -o ForwardAgent=yes"

    def test_one_set_by_hand_in_a_kept_env_file_is_left_alone(self, project):
        project.provisioned()
        env_sh = project.ws / "env.sh"
        env_sh.write_text(env_sh.read_text().replace(
            'ANSIBLE_SSH_ARGS="-F $SSH_CONFIG"',
            'ANSIBLE_SSH_ARGS="-o ForwardAgent=yes -F $SSH_CONFIG"'))

        env = project.task_env()

        assert env["ANSIBLE_SSH_ARGS"] == "-o ForwardAgent=yes -F ssh_config"



# ---------------------------------------------------------------------------
# update and a missing key pair: made only when every VM can be given it
# ---------------------------------------------------------------------------

class TestUpdateAndAMissingKeyPair:
    """``up`` names a missing pair and points at ``update``. ``update`` makes
    a new one and adds it to the VMs, a stopped one once it runs (a later
    ``update``); not when a VM sharing it could never be given it."""

    def _lose_the_pair(self, project):
        key = project.ws / "id_ed25519_boxman"
        key.unlink()
        key.with_name(key.name + ".pub").unlink()
        return key

    def test_a_running_vm_is_given_the_new_one(self, project):
        project.provisioned()
        key = self._lose_the_pair(project)

        assert project.cli("update", "-y") == 0

        assert key.is_file()
        assert project.host.trusts_the_pair()

    def test_a_stopped_vm_is_given_it_by_a_later_update(self, project):
        project.provisioned()
        state = project.host.state()
        state["domains"][DOMAIN] = "shut off"
        project.host.save(state)
        key = self._lose_the_pair(project)

        assert project.cli("update", "-y") == 0
        assert key.is_file() and not project.host.trusts_the_pair()
        assert project.cli("up") == 0              # adds no key
        assert not project.host.trusts_the_pair()
        assert project.cli("update", "-y") == 0

        assert project.host.trusts_the_pair()

    def test_none_for_a_cluster_without_an_admin_pass(self, project,
                                                     captured_logs):
        project.conf.write_text(project.conf.read_text().replace(
            "    admin_pass: secret\n", ""))
        project.provisioned()
        key = self._lose_the_pair(project)
        captured_logs.clear()

        assert project.cli("update", "-y") == 0

        assert not key.exists()
        assert [w for w in _warnings(captured_logs) if "key pair" in w] == [
            f"the ssh key pair {key} is missing, and boxman makes no new one: "
            f"c1/vm01 (its cluster has no admin_pass) could never be given it; "
            f"restore it"]

    def test_a_cluster_that_shares_it_is_left_out_too(self, project,
                                                      captured_logs):
        """c2 has no admin_pass, so the workspace's pair is not made; c1,
        which shares it, is not asked for a key it does not have: a warning,
        exit 0, not one failure per VM."""
        text = project.conf.read_text()
        c2 = text[text.index("  c1:\n"):text.index("tasks:\n")]
        c2 = (c2.replace("  c1:\n", "  c2:\n").replace("/c1\n", "/c2\n")
              .replace("    admin_pass: secret\n", "")
              .replace("        network: 10.77.0.0/24\n",
                       "        ip:\n          address: '10.78.0.1'\n"
                       "          netmask: '255.255.255.0'\n")
              .replace("      mgmt:\n", "      mgmt2:\n")
              .replace("network_source: mgmt\n", "network_source: mgmt2\n"))
        project.conf.write_text(text.replace("tasks:\n", c2 + "tasks:\n"))
        project.provisioned()
        key = self._lose_the_pair(project)
        captured_logs.clear()

        assert project.cli("update", "-y") == 0

        assert not key.exists()
        assert _errors(captured_logs) == []
        assert [w for w in _warnings(captured_logs) if "key pair" in w] == [
            f"the ssh key pair {key} is missing, and boxman makes no new one: "
            f"c2/vm01 (its cluster has no admin_pass) could never be given it; "
            f"restore it"]


def test_none_for_a_windows_vm(tmp_path):
    """Its key came from its answer ISO: ``update`` holds a missing pair."""
    from conftest import make_bare_manager
    mgr = make_bare_manager({
        "project": PROJECT, "workspace": {"path": str(tmp_path)},
        "provider": {"libvirt": {}},
        "clusters": {"c1": {"workdir": str(tmp_path / "c1"),
                            "admin_pass": "secret",
                            "vms": {"vm01": {}, "win": {"os": "windows"}}}}})

    assert mgr._pairs_some_vm_never_gets() == {str(tmp_path / "id_ed25519_boxman")}
    mgr.logger.warning.assert_called_once_with(
        f"the ssh key pair {tmp_path / 'id_ed25519_boxman'} is missing, and "
        f"boxman makes no new one: c1/win (Windows: its key came from its "
        f"answer ISO) could never be given it; restore it")


# ---------------------------------------------------------------------------
# provision with a workspace file it cannot write: one line, nothing made
# ---------------------------------------------------------------------------

def _registered(project_name: str) -> bool:
    import boxman.config_cache as config_cache
    cache = Path(os.path.expanduser(config_cache.DEFAULT_CACHE_DIR)) / "projects.json"
    return cache.is_file() and project_name in json.loads(cache.read_text())


class TestAFileProvisionCannotWrite:
    """Checked with the other validators: exit 2, one line naming the key
    and the path, no command run, the project not registered."""

    CASES = {
        "env_file": ("  env_file: {afile}/env.sh\n", "workspace.env_file",
                     "{afile}/env.sh", "Not a directory"),
        "ansible_config": ("  ansible_config: {afile}/my.cfg\n",
                           "workspace.ansible_config", "{afile}/my.cfg",
                           "Not a directory"),
        "workspace.files": ("  files:\n    notes.txt: x\n", "workspace.files",
                            "{ws}/notes.txt", "Is a directory"),
        "cluster files": ("", "clusters.c1.files", "{ws}/c1/extra.txt",
                          "Is a directory"),
    }

    @pytest.mark.parametrize("case", list(CASES))
    def test_is_refused_before_anything(self, project, captured_logs, case):
        lines, owner, path, why = self.CASES[case]
        afile = project.user / "afile"
        afile.write_text("a file, not a folder\n")
        for folder in ("notes.txt", "c1/extra.txt"):     # where a file goes
            (project.ws / folder).mkdir(parents=True)
        project.write(lines.format(afile=afile))
        path = path.format(afile=afile, ws=project.ws)

        assert project.cli("provision") == 2

        assert _errors(captured_logs) == [f"{owner}: cannot write {path}: {why}"]
        assert not [c for c in project.shell.calls if "virsh" in c.command]
        assert not _registered(PROJECT)

    def test_a_workspace_path_under_a_file(self, project, captured_logs):
        afile = project.user / "afile"
        afile.write_text("a file, not a folder\n")
        project.conf.write_text(project.conf.read_text().replace(
            str(project.ws), str(afile / "ws")))

        assert project.cli("provision") == 2

        assert _errors(captured_logs) == [
            f"workspace.path: cannot write {afile}/ws/env.sh: Not a directory"]
        assert not _registered(PROJECT)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
    def test_a_folder_it_may_not_write_into(self, project, captured_logs):
        folder = project.user / "ro"
        folder.mkdir(mode=0o500)
        project.write(f"  env_file: {folder}/env.sh\n")
        try:
            assert project.cli("provision") == 2
        finally:
            folder.chmod(0o700)

        assert _errors(captured_logs) == [
            f"workspace.env_file: cannot write {folder}/env.sh: Permission denied"]

    def test_a_write_it_could_not_foresee(self, project, captured_logs,
                                          monkeypatch):
        """A full disk: the write's own error, one line too."""
        import errno
        real = os.makedirs
        full = str(project.ws / "inventory")

        def makedirs(name, *args, **kwargs):
            if str(name) == full:
                raise OSError(errno.ENOSPC, "No space left on device", full)
            return real(name, *args, **kwargs)
        monkeypatch.setattr(os, "makedirs", makedirs)

        assert project.cli("provision") == 2

        assert _errors(captured_logs)[-1] == (
            f"workspace.path: cannot write {full}: No space left on device")


# ---------------------------------------------------------------------------
# the env's paths: absolute under workspace.path, wherever a task runs
# ---------------------------------------------------------------------------

#: the env file boxman wrote before the comment line (dfbc04e)
OLD_ENV_SH = ("export INVENTORY=inventory\nexport SSH_CONFIG=ssh_config\n"
              "export GATEWAYHOST=c1_vm01\nexport ANSIBLE_CONFIG=ansible.cfg\n"
              'export ANSIBLE_INVENTORY="$INVENTORY"\n'
              'export ANSIBLE_SSH_ARGS="-F $SSH_CONFIG"\n')


def _a_task_elsewhere(project) -> Path:
    """A task ``elsewhere`` with a ``workdir:`` of its own, and no cluster
    ``ssh_config:`` (the env file's is the one in play)."""
    elsewhere = project.user / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    project.conf.write_text(
        project.conf.read_text().replace("    ssh_config: ssh_config\n", "")
        + f"  elsewhere:\n    description: a folder of its own\n"
          f"    workdir: {elsewhere}\n    command: \"true\"\n")
    return elsewhere


def _task(project, name):
    project.shell.calls.clear()
    assert project.cli("run", name) == 0
    [call] = [c for c in project.shell.calls if c.command == "true"]
    return call.kwargs["env"], call.kwargs["cwd"]


class TestEnvPathsResolvedAtLoad:

    def test_a_task_elsewhere_reaches_its_files(self, project):
        elsewhere = _a_task_elsewhere(project)
        project.provisioned()

        env, cwd = _task(project, "elsewhere")

        ws = project.ws
        assert cwd == str(elsewhere)
        assert env["SSH_CONFIG"] == f"{ws}/ssh_config"
        assert env["ANSIBLE_SSH_ARGS"] == f"-F {ws}/ssh_config"
        assert env["ANSIBLE_CONFIG"] == f"{ws}/ansible.cfg"
        for name in ("SSH_CONFIG", "ANSIBLE_CONFIG", "INVENTORY"):
            assert os.path.exists(os.path.join(cwd, env[name])), name

    @pytest.mark.skipif(not shutil.which("ssh"), reason="no ssh client")
    def test_ssh_reads_it_from_there(self, project):
        _a_task_elsewhere(project)
        project.provisioned()
        env, cwd = _task(project, "elsewhere")

        seen = subprocess.run(
            ["ssh", "-G", *shlex.split(env["ANSIBLE_SSH_ARGS"]), "c1_vm01"],
            cwd=cwd, capture_output=True, text=True)

        assert seen.returncode == 0, seen.stderr
        assert "hostname 10.77.0.10" in seen.stdout.splitlines()

    def test_a_kept_env_file_is_read_so_untouched(self, project,
                                                  captured_logs):
        """One from before (relative, no comment line): kept by provision,
        not warned about, and its paths reach a task elsewhere."""
        _a_task_elsewhere(project)
        (project.ws).mkdir(parents=True)
        env_sh = project.ws / "env.sh"
        env_sh.write_text(OLD_ENV_SH)
        project.provisioned()

        env, _cwd = _task(project, "elsewhere")

        assert env_sh.read_text() == OLD_ENV_SH
        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert env["ANSIBLE_CONFIG"] == f"{project.ws}/ansible.cfg"
        assert not [w for w in _warnings(captured_logs)
                    if w.startswith("kept the env file")]

    def test_what_the_user_set_is_left_alone(self, project):
        """In extra_env_files, and a hand-set ANSIBLE_SSH_ARGS: as written."""
        project.write("  extra_env_files: [mine.env]\n")
        _a_task_elsewhere(project)
        project.provisioned()
        (project.ws / "mine.env").write_text(
            "export ANSIBLE_CONFIG=mine.cfg\n"
            'export ANSIBLE_SSH_ARGS="-F my_ssh -o ForwardAgent=yes"\n')

        env, _cwd = _task(project, "elsewhere")

        assert env["ANSIBLE_CONFIG"] == "mine.cfg"
        assert env["ANSIBLE_SSH_ARGS"] == "-F my_ssh -o ForwardAgent=yes"
        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"

    def test_a_value_the_env_file_does_not_set_is_left_alone(
            self, project, monkeypatch):
        """Only what the env file assigns is boxman's: a relative
        ANSIBLE_CONFIG the user's environment exports, beside a kept env
        file that sets none, reaches the task as written."""
        _a_task_elsewhere(project)
        project.ws.mkdir(parents=True)
        (project.ws / "env.sh").write_text(
            "export INVENTORY=inventory\nexport SSH_CONFIG=ssh_config\n"
            "export GATEWAYHOST=c1_vm01\n")
        project.provisioned()
        monkeypatch.setenv("ANSIBLE_CONFIG", "theirs.cfg")

        env, _cwd = _task(project, "elsewhere")

        assert env["ANSIBLE_CONFIG"] == "theirs.cfg"
        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"

    def test_one_already_sourced_in_the_users_shell(self, project,
                                                    monkeypatch):
        """The user sourced env.sh before ``boxman run``: its values are
        the process's already (sourcing it changes none), and still
        resolved."""
        _a_task_elsewhere(project)
        project.provisioned()
        for name, value in (("SSH_CONFIG", "ssh_config"),
                            ("ANSIBLE_SSH_ARGS", "-F ssh_config"),
                            ("ANSIBLE_CONFIG", "ansible.cfg")):
            monkeypatch.setenv(name, value)

        env, _cwd = _task(project, "elsewhere")

        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert env["ANSIBLE_SSH_ARGS"] == f"-F {project.ws}/ssh_config"
        assert env["ANSIBLE_CONFIG"] == f"{project.ws}/ansible.cfg"

    def test_the_workspace_keys(self, project):
        project.write("  ansible_config: conf/my.cfg\n"
                      "  ssh_config: sshdir/ssh_config\n")
        _a_task_elsewhere(project)
        project.provisioned()

        env, _cwd = _task(project, "elsewhere")

        assert env["ANSIBLE_CONFIG"] == f"{project.ws}/conf/my.cfg"
        assert env["SSH_CONFIG"] == f"{project.ws}/sshdir/ssh_config"
        assert env["ANSIBLE_SSH_ARGS"] == f"-F {project.ws}/sshdir/ssh_config"

    def test_an_env_file_elsewhere_is_read_against_workspace_path(
            self, project):
        """Its relative paths name what boxman writes under workspace.path,
        not beside the env file."""
        project.write(f"  env_file: {project.user}/my.env\n")
        _a_task_elsewhere(project)
        project.provisioned()

        env, _cwd = _task(project, "elsewhere")

        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert env["ANSIBLE_CONFIG"] == f"{project.ws}/ansible.cfg"

    def test_with_no_workspace_path_as_written(self, project):
        """boxman writes no env file then: the one sourced is the user's."""
        mine = project.user / "my.env"
        mine.write_text("export ANSIBLE_CONFIG=my.cfg\n")
        project.conf.write_text(project.conf.read_text().replace(
            f"workspace:\n  path: {project.ws}\n",
            f"workspace:\n  env_file: {mine}\n"))
        project.provisioned()

        env, _cwd = _task(project, "show")

        assert env["ANSIBLE_CONFIG"] == "my.cfg"


def test_the_env_file_says_where_to_source_it(project):
    """Its first line, a comment: a kept file without it is not stale
    (test_a_kept_env_file_is_read_so_untouched)."""
    project.provisioned()

    first = (project.ws / "env.sh").read_text().splitlines()[0]

    assert first == (f"# boxman: the relative paths below are under "
                     f"{project.ws}: source this file there")


# ---------------------------------------------------------------------------
# a plain run covers the whole project
# ---------------------------------------------------------------------------

def _two_clusters(project, c2_ssh_config="ssh_config"):
    """A second cluster, c2, a copy of c1 on a network of its own, writing
    its VMs into *c2_ssh_config*."""
    text = project.conf.read_text()
    c2 = text[text.index("  c1:\n"):text.index("tasks:\n")]
    c2 = (c2.replace("  c1:\n", "  c2:\n").replace("/c1\n", "/c2\n")
          .replace("    ssh_config: ssh_config\n",
                   f"    ssh_config: {c2_ssh_config}\n")
          .replace("        network: 10.77.0.0/24\n",
                   "        ip:\n          address: '10.78.0.1'\n"
                   "          netmask: '255.255.255.0'\n")
          .replace("      mgmt:\n", "      mgmt2:\n")
          .replace("network_source: mgmt\n", "network_source: mgmt2\n"))
    project.conf.write_text(text.replace("tasks:\n", c2 + "tasks:\n"))


def _hosts(inventory: str) -> list[str]:
    path = os.path.join(inventory, "01-hosts.yml")
    return sorted(yaml.safe_load(Path(path).read_text())["all"]["hosts"])


class TestAPlainRunCoversTheProject:
    """With no --cluster: the only cluster's tree in a project of one, the
    whole project in a project of several, or a one-line refusal when the
    whole project cannot be served."""

    def test_several_clusters_both_reached(self, project):
        _two_clusters(project)
        project.provisioned()

        env = project.task_env()
        c2 = project.task_env("--cluster", "c2")

        assert env["INVENTORY"] == f"{project.ws}/inventory"
        assert _hosts(env["INVENTORY"]) == ["c1_vm01", "c2_vm01"]
        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert _hosts(c2["INVENTORY"]) == ["c2_vm01"]

    @pytest.mark.skipif(not shutil.which("ansible-inventory"),
                        reason="no ansible")
    def test_ansible_lists_both(self, project):
        _two_clusters(project)
        project.provisioned()
        env = project.task_env()

        graph = subprocess.run(["ansible-inventory", "--graph"], env=env,
                               capture_output=True, text=True).stdout

        assert "c1_vm01" in graph and "c2_vm01" in graph

    @pytest.mark.parametrize("argv", [["run", "show"], ["run", "--cmd", "true"],
                                      ["ssh"]], ids=" ".join)
    def test_refused_when_the_clusters_write_two_files(self, project,
                                                       captured_logs, argv):
        _two_clusters(project, "ssh_config_c2")
        project.provisioned()
        project.shell.calls.clear()
        captured_logs.clear()

        assert project.cli(*argv) == 2

        assert _errors(captured_logs) == [
            f"the project's clusters write 2 ssh_config files (c1: "
            f"{project.ws}/ssh_config; c2: {project.ws}/ssh_config_c2), so a "
            f"run over the whole project cannot reach every host: name one "
            f"with --cluster"]
        assert not [c for c in project.shell.calls
                    if c.command == "true" or c.argv[:1] == ["ssh"]]

    def test_refused_without_a_workspace_path(self, project, captured_logs):
        _two_clusters(project)
        project.conf.write_text(project.conf.read_text().replace(
            f"workspace:\n  path: {project.ws}\n", ""))
        project.provisioned()
        project.shell.calls.clear()
        captured_logs.clear()

        assert project.cli("run", "show") == 2

        assert _errors(captured_logs) == [
            "the project has no workspace.path, so there is no inventory of "
            "the whole project: name a cluster with --cluster"]
        assert not [c for c in project.shell.calls if c.command == "true"]

    @pytest.mark.parametrize("workspace_path", [True, False],
                             ids=["workspace.path", "no workspace.path"])
    def test_one_cluster_is_its_own_tree(self, project, workspace_path):
        if not workspace_path:
            project.conf.write_text(project.conf.read_text().replace(
                f"workspace:\n  path: {project.ws}\n", ""))
        project.provisioned()

        project.shell.calls.clear()
        assert project.cli("run", "show") == 0
        [call] = [c for c in project.shell.calls if c.command == "true"]

        assert call.kwargs["env"]["INVENTORY"] == f"{project.ws}/c1/inventory"
        assert call.kwargs["cwd"] == str(project.ws if workspace_path
                                         else project.ws / "c1")

    def test_ssh_to_a_vm_through_its_own_clusters_file(self, project):
        """Named, its cluster is known: never refused for the project's
        shape, and its own ssh_config, not the first cluster's."""
        _two_clusters(project, "ssh_config_c2")
        project.provisioned()

        for vm, ssh_config in (("c1_vm01", "ssh_config"),
                               ("c2_vm01", "ssh_config_c2")):
            project.shell.calls.clear()
            assert project.cli("ssh", vm) == 0
            [call] = [c for c in project.shell.calls if c.argv[:1] == ["ssh"]]
            assert call.argv == ["ssh", "-F", f"{project.ws}/{ssh_config}",
                                 "-t", vm]


class TestAWholeProjectRunWithNoEnvFile:
    """Its env.sh gone: the project's one ssh_config is the run's, as the
    first cluster's ssh_config: key gave it before a run covered the whole
    project; a value the user set wins; one cluster keeps its own tree."""

    def test_falls_back_to_the_projects_ssh_config(self, project):
        _two_clusters(project)
        project.provisioned()
        (project.ws / "env.sh").unlink()

        env = project.task_env()
        project.shell.calls.clear()
        # a name no VM has as its alias: the whole project's ssh (no
        # GATEWAYHOST without the env file, so a bare ssh names none)
        assert project.cli("ssh", "vm01") == 0
        [ssh] = [c for c in project.shell.calls if c.argv[:1] == ["ssh"]]

        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert env["ANSIBLE_SSH_ARGS"] == f"-F {project.ws}/ssh_config"
        assert ssh.argv[:3] == ["ssh", "-F", f"{project.ws}/ssh_config"]

    def test_a_value_the_user_set_wins(self, project):
        project.write("  extra_env_files: [mine.env]\n")
        _two_clusters(project)
        project.provisioned()
        (project.ws / "env.sh").unlink()
        (project.ws / "mine.env").write_text("export SSH_CONFIG=my_ssh\n")

        env = project.task_env()

        assert env["SSH_CONFIG"] == "my_ssh"
        assert "ANSIBLE_SSH_ARGS" not in env

    def test_one_cluster_unchanged(self, project):
        """Its cluster's ssh_config: key, as before."""
        project.provisioned()
        (project.ws / "env.sh").unlink()

        env = project.task_env()

        assert env["SSH_CONFIG"] == f"{project.ws}/ssh_config"
        assert "ANSIBLE_SSH_ARGS" not in env


def _with_an_empty_workspace_key(project) -> str:
    """The conf, ``workspace:`` with nothing under it; returns the same
    conf without the key."""
    without = project.conf.read_text().replace(
        f"workspace:\n  path: {project.ws}\n", "")
    project.conf.write_text(without.replace("project:", "workspace:\nproject:", 1))
    return without


@pytest.mark.parametrize("argv", [["conf"], ["ps"], ["run", "--cmd", "true"]],
                         ids=" ".join)
def test_an_empty_workspace_key_is_no_workspace(project, captured_logs, argv):
    """No traceback, and what the verb does with no ``workspace:`` at all."""
    without = _with_an_empty_workspace_key(project)
    results = []
    for text in (None, without):
        if text:
            project.conf.write_text(text)
        captured_logs.clear()
        code = project.cli(*argv)
        results.append((code, [r.getMessage() for r in captured_logs.records
                               if r.levelno >= logging.WARNING]))

    assert results[0] == results[1]


def test_provision_with_an_empty_workspace_key(project, captured_logs):
    _with_an_empty_workspace_key(project)

    code = project.cli("provision")

    assert code != 1                    # what a traceback ends in
    assert not [r for r in captured_logs.records
                if "AttributeError" in r.getMessage()]
    assert project.host.state()["domains"]     # it got as far as the VMs


def test_the_ansible_cfg_sets_no_ansible_managed(project):
    """``ansible_managed`` is deprecated in ansible-core 2.21
    (DEFAULT_MANAGED_STR), and nothing boxman ships reads it; the rest of
    the file is as it was."""
    project.provisioned()

    cfg = (project.ws / "ansible.cfg").read_text()

    assert "ansible_managed" not in cfg
    for line in ("forks = 10", "fact_caching = jsonfile",
                 "pipelining = True", "[ssh_connection]"):
        assert line in cfg.splitlines()
