"""
What ``make test-vm-up`` asks of the test-runner VM once it is provisioned
(``data/dev/test-runner/check-tools.sh``), with stand-ins for the tools, for
``ssh`` and for boxman: the script and the two make targets are run for real.

The runner is cloned from a base template that ``provision`` reuses however
old it is. One built before the runner's config installed containerlab gave
a runner without it, and nothing said so until the integration tier failed.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess

import pytest
import yaml
from tests import test_provision_boxes as boxes

pytestmark = pytest.mark.unit

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(REPO, "data", "dev", "test-runner")
SCRIPT = os.path.join(RUNNER, "check-tools.sh")

#: what the script and the recipes run that is not under test
PLAIN_TOOLS = ("cat", "grep", "sed", "sh")

#: what the two print, from their sources at the pinned tags
#: (containerlab cmd/version.go, oras cmd/oras/root/version.go)
CONTAINERLAB_SAYS = """\
  ____ ___  _   _ _____  _    ___ _   _ _____ ____  _       _
    version: {version}
     commit: 2abf1c1f6
       date: 2026-08-30T10:11:12Z
     source: https://github.com/srl-labs/containerlab
 rel. notes: https://containerlab.dev/rn/0.79/
"""
ORAS_SAYS = """\
Version:        {version}
Go version:     go1.25.3
OS/Arch:        linux/amd64
Git commit:     4d2a2c0a1b6c1e3f5a7d9b0c2e4f6a8b0c2d4e6f
Git tree state: clean
"""
REBUILD = "    make test-vm-destroy\n    make test-vm-up rebuild=1\n"


@pytest.fixture(scope="module")
def pins() -> dict[str, str]:
    """The versions the runner's config installs: the ``NAME=value`` lines
    of its cloud-init, read from the config as boxman renders it."""
    before = os.environ.get("BOXMAN_CONF_DIR")
    os.environ["BOXMAN_CONF_DIR"] = RUNNER
    try:
        config = boxes.parse_box_config(RUNNER)
    finally:
        if before is None:
            del os.environ["BOXMAN_CONF_DIR"]
        else:
            os.environ["BOXMAN_CONF_DIR"] = before
    (template,) = config["templates"].values()
    setup = yaml.safe_load(template["cloudinit"])["runcmd"][-1]
    return dict(line.strip().split("=", 1) for line in setup.splitlines()
                if line.strip().startswith(("CONTAINERLAB_", "ORAS_")))


class Runner:
    """A directory that is the whole ``PATH``: what is in it is what the
    runner has. The host's own docker or virt-sysprep is not found."""

    def __init__(self, tmp_path, pins):
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name in PLAIN_TOOLS:
            os.symlink(shutil.which(name), self.bin / name)
        self.kvm = tmp_path / "kvm"
        self.kvm.touch()
        self.log = tmp_path / "ran"
        self.pins = pins
        self.has("containerlab", CONTAINERLAB_SAYS.format(
            version=pins["CONTAINERLAB_VERSION"]))
        self.has("oras", ORAS_SAYS.format(version=pins["ORAS_VERSION"]))
        self.has("virt-sysprep")
        self.has("docker")

    def has(self, name: str, says: str = "", code: int = 0) -> None:
        """Put *name* on the runner: it records its arguments, prints *says*
        and ends with *code*."""
        tool = self.bin / name
        tool.write_text(
            "#!/bin/sh\n"
            f"echo \"{name} $*\" >> '{self.log}'\n"
            f"cat <<'SAYS'\n{says}SAYS\n"
            f"exit {code}\n")
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)

    def lacks(self, name: str) -> None:
        (self.bin / name).unlink()

    def ran(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    @property
    def env(self) -> dict[str, str]:
        return {"PATH": str(self.bin), "TEST_RUNNER_KVM": str(self.kvm)}

    def check(self, *versions: str):
        """Run the script, as the runner would, for *versions* or the pins."""
        versions = versions or (self.pins["CONTAINERLAB_VERSION"],
                                self.pins["ORAS_VERSION"])
        return subprocess.run(
            [shutil.which("sh"), SCRIPT, *versions], env=self.env,
            capture_output=True, text=True, timeout=60)

    def make(self, *words: str):
        """Run ``make`` at the top of the repository. ``ssh`` to the runner
        is a shell here, and ``python`` is whatever :meth:`has` put there."""
        return subprocess.run(
            [shutil.which("make"), "-C", REPO, "--no-print-directory", *words,
             "TEST_VM_SSH=sh -c"], env=self.env,
            capture_output=True, text=True, timeout=120)


@pytest.fixture
def runner(tmp_path, pins):
    return Runner(tmp_path, pins)


def _lines(result) -> list[str]:
    return result.stdout.splitlines()


class TestARunnerWithEverything:

    def test_passes_and_names_each_thing_it_checked(self, runner, pins):
        result = runner.check()
        assert (result.returncode, result.stderr) == (0, "")
        assert _lines(result) == [
            f"ok       containerlab {pins['CONTAINERLAB_VERSION']}",
            f"ok       oras {pins['ORAS_VERSION']}",
            "ok       virt-sysprep",
            "ok       docker",
            f"ok       {runner.kvm}",
        ]

    def test_asks_the_two_pinned_tools_for_their_version(self, runner):
        runner.check()
        assert runner.ran() == ["containerlab version", "oras version"]


class TestARunnerFromAnOlderTemplate:

    @pytest.mark.parametrize("tool", ["containerlab", "oras", "virt-sysprep",
                                      "docker"])
    def test_a_missing_tool_fails_it_and_says_how_to_rebuild(self, runner, tool):
        runner.lacks(tool)
        result = runner.check()
        assert result.returncode == 1
        (line,) = [said for said in _lines(result) if said.startswith("MISSING")]
        assert line.startswith(f"MISSING  {tool}: not installed")
        assert "built before\nthe config installed it" in result.stderr
        assert "test-runner-ubuntu-24.04-base-template" in result.stderr
        assert result.stderr.endswith(REBUILD)

    def test_the_other_checks_are_still_made(self, runner):
        """One run says everything that is missing."""
        runner.lacks("containerlab")
        runner.lacks("docker")
        assert [said.split()[:2] for said in _lines(runner.check())] == [
            ["MISSING", "containerlab:"], ["ok", "oras"],
            ["ok", "virt-sysprep"], ["MISSING", "docker:"],
            ["ok", str(runner.kvm)]]

    @pytest.mark.parametrize("tool,says", [
        ("containerlab", CONTAINERLAB_SAYS), ("oras", ORAS_SAYS)])
    def test_another_version_of_a_pinned_tool_fails_it(self, runner, tool, says):
        runner.has(tool, says.format(version="0.0.1"))
        result = runner.check()
        assert result.returncode == 1
        assert f"MISSING  {tool} " in result.stdout
        assert "another version is installed" in result.stdout
        assert result.stderr.endswith(REBUILD)

    @pytest.mark.parametrize("installed", ["11.3.60", "1.3.60", "11.3.6",
                                           "1.3.6.1", "1x3x6"])
    def test_a_version_is_not_found_inside_a_longer_one(self, runner, installed):
        runner.has("oras", ORAS_SAYS.format(version=installed))
        result = runner.check("0.79.0", "1.3.6")
        assert "MISSING  oras 1.3.6: another version" in result.stdout
        assert result.returncode == 1

    def test_a_tool_that_fails_to_say_its_version_fails_it(self, runner, pins):
        runner.has("oras", ORAS_SAYS.format(version=pins["ORAS_VERSION"]), code=1)
        assert runner.check().returncode == 1

    def test_the_versions_to_check_must_be_given(self, runner):
        result = subprocess.run([shutil.which("sh"), SCRIPT], env=runner.env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode != 0
        assert "the containerlab version conf.yml pins" in result.stderr
        assert result.stdout == ""


class TestARunnerWithNoKvm:

    def test_fails_and_blames_the_host_not_the_template(self, runner):
        runner.kvm.unlink()
        result = runner.check()
        assert result.returncode == 1
        assert f"MISSING  {runner.kvm}" in result.stdout
        assert "nested virtualization is off" in result.stderr
        assert "rebuild=1" not in result.stderr


class TestTheVersionsTheConfigPins:
    """The Makefile reads them from the config; the check is given them."""

    def test_they_are_versions_and_a_sha256(self, pins):
        assert sorted(pins) == ["CONTAINERLAB_VERSION", "ORAS_SHA256",
                                "ORAS_VERSION"]
        for name in ("CONTAINERLAB_VERSION", "ORAS_VERSION"):
            assert pins[name].replace(".", "").isdigit() and "." in pins[name]
        assert len(pins["ORAS_SHA256"]) == 64
        assert int(pins["ORAS_SHA256"], 16) >= 0

    def test_make_hands_the_check_the_pinned_versions(self, runner, pins):
        result = runner.make("-n", "test-vm-check")
        assert result.returncode == 0, result.stderr
        assert _lines(result) == [
            f"sh -c 'sh -s -- {pins['CONTAINERLAB_VERSION']} "
            f"{pins['ORAS_VERSION']}' < data/dev/test-runner/check-tools.sh"]


class TestMakeTestVmUp:

    PROVISION = ("python src/boxman/scripts/app.py --conf "
                 "data/dev/test-runner/conf.yml provision")

    def test_provisions_then_checks_the_runner(self, runner, pins):
        runner.has("python")
        result = runner.make("test-vm-up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert runner.ran() == [self.PROVISION, "containerlab version",
                                "oras version"]
        assert f"ok       oras {pins['ORAS_VERSION']}" in result.stdout

    def test_fails_when_the_runner_lacks_a_tool(self, runner):
        runner.has("python")
        runner.lacks("oras")
        result = runner.make("test-vm-up")
        assert result.returncode != 0
        assert "MISSING  oras: not installed" in result.stdout
        assert REBUILD in result.stderr

    def test_a_failed_provision_is_not_checked(self, runner):
        runner.has("python", code=2)
        result = runner.make("test-vm-up")
        assert result.returncode != 0
        assert runner.ran() == [self.PROVISION]

    def test_rebuild_1_rebuilds_the_base_template(self, runner):
        runner.has("python")
        assert runner.make("test-vm-up", "rebuild=1").returncode == 0
        assert runner.ran()[0] == f"{self.PROVISION} --rebuild-templates"

    @pytest.mark.parametrize("value", ["", "0"])
    def test_no_other_value_does(self, runner, value):
        runner.has("python")
        assert runner.make("test-vm-up", f"rebuild={value}").returncode == 0
        assert runner.ran()[0] == self.PROVISION
