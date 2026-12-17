"""
What ``make test-vm-up`` asks of the test-runner VM once it is provisioned
(``data/dev/test-runner/check-tools.sh``), with stand-ins for the tools, for
``ssh`` and for boxman: the script and the two make targets are run for real.

The runner is cloned from a base template that ``provision`` reuses however
old it is. One built before the runner's config installed containerlab gave
a runner without it, and nothing said so until the integration tier failed.
"""

from __future__ import annotations

import math
import os
import re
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

#: What ``containerlab version`` of 0.79.0 prints. The banner is
#: ``cmd/assets/logo.txt`` at the tag, colour codes and all, which the command
#: prints with one more newline; the five lines are ``cmd/version.go``'s,
#: with the commit and the date the release's linux/amd64 binary carries.
CONTAINERLAB_0_79_0 = (
    "\n"
    " ⣴⡾⠛⠛⠖ ⢠⣶⠟⠛⢷⣦ ⢸⣿⣧  ⣿ ⠘⠛⢻⡟⠛⠛  ⣾⣿⡀  ⣿⡇ ⣿⣿⡄ ⢸⡇ ⣿⡟⠛⠛⠃⢸⣿⠛⠛⣷⡄ \x1b[38;2;0;201;255m⣿⡇\x1b[0m      \x1b[38;2;0;201;255m⣿⡇\x1b[0m    \n"
    "⢸⣿     ⣿⡇   ⣿⡇⢸⣿⠹⣧⡀⣿   ⢸⡇   ⣸⡏⢹⣧  ⣿⡇ ⣿⡏⢿⣄⢸⡇ ⣿⣧⣤⣤ ⢸⣿⣀⣀⣾⠇ \x1b[38;2;0;201;255m⣿⡇⠐⠟⠛⢿⡆\x1b[0m \x1b[38;2;0;201;255m⣿⡷⠛⢿⣆\x1b[0m \n"
    "⠘⣿⣄  ⡀ ⢻⣧⡀ ⣠⣿⠃⢸⣿ ⠘⣷⣿   ⢸⡇  ⢠⣿⠷⠶⢿⡆ ⣿⡇ ⣿⡇ ⢻⣾⡇ ⣿⡇   ⢸⣿⠉⢻⣧⡀ \x1b[38;2;0;201;255m⣿⡇⢰⡟⠛⣻⡇\x1b[0m \x1b[38;2;0;201;255m⣿⡇\x1b[0m \x1b[38;2;0;201;255m⣸⡿\x1b[0m \n"
    " ⠈⠙⠛⠛⠉  ⠉⠛⠛⠋⠁ ⠘⠛  ⠈⠛   ⠘⠃  ⠚⠃  ⠘⠛ ⠛⠃ ⠛⠃  ⠙⠃ ⠛⠛⠛⠛⠃⠘⠛  ⠙⠓ \x1b[38;2;0;201;255m⠛⠃⠈⠛⠛⠙⠃\x1b[0m \x1b[38;2;0;201;255m⠛⠛⠛⠛⠁\x1b[0m \n"
    "\n"
    "    version: 0.79.0\n"
    "     commit: 5ae50094a\n"
    "       date: 2026-08-21T12:00:52Z\n"
    "     source: https://github.com/srl-labs/containerlab\n"
    " rel. notes: https://containerlab.dev/rn/0.79/\n")

#: What ``oras version`` of 1.3.6 prints: ``cmd/oras/root/version.go`` at the
#: tag, with the Go version and the commit the release's linux/amd64 binary
#: carries.
ORAS_1_3_6 = (
    "Version:        1.3.6\n"
    "Go version:     go1.26.9\n"
    "OS/Arch:        linux/amd64\n"
    "Git commit:     9b1fc815f6b7fba743f08b9b5c5846639cc11d3c\n"
    "Git tree state: clean\n")

#: the same, for a tool that reports another version
CONTAINERLAB_SAYS = CONTAINERLAB_0_79_0.replace("0.79.0", "{version}")
ORAS_SAYS = ORAS_1_3_6.replace("1.3.6", "{version}")
SAYS = {"containerlab": CONTAINERLAB_SAYS, "oras": ORAS_SAYS}
REBUILD = "    make test-vm-destroy\n    make test-vm-up rebuild=1\n"


def df_says(gb: float) -> str:
    """What ``df -Pk /`` prints of a root filesystem of *gb* GB: the two
    lines POSIX gives it, sizes in 1024-byte blocks."""
    blocks = round(gb * 1024 * 1024)
    used = min(blocks, 8 * 1024 * 1024)
    return (
        "Filesystem     1024-blocks    Used Available Capacity Mounted on\n"
        f"/dev/vda1      {blocks:>11} {used} {blocks - used}       9% /\n")


@pytest.fixture(scope="module")
def template() -> dict:
    """The runner's one template, from its config as boxman renders it."""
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
    return template


@pytest.fixture(scope="module")
def pins(template) -> dict[str, str]:
    """The versions the runner's config installs: the ``NAME=value`` lines
    of its cloud-init."""
    setup = yaml.safe_load(template["cloudinit"])["runcmd"][-1]
    return dict(line.strip().split("=", 1) for line in setup.splitlines()
                if line.strip().startswith(("CONTAINERLAB_", "ORAS_")))


@pytest.fixture(scope="module")
def disk_size(template) -> str:
    """The disk the runner's config gives it, as it is written there."""
    return str(template["disk_size"])


class Runner:
    """A directory that is the whole ``PATH``: what is in it is what the
    runner has. The host's own docker or virt-sysprep is not found."""

    def __init__(self, tmp_path, pins, disk_size):
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name in PLAIN_TOOLS:
            os.symlink(shutil.which(name), self.bin / name)
        self.kvm = tmp_path / "kvm"
        self.kvm.touch()
        self.log = tmp_path / "ran"
        self.pins = pins
        self.disk = disk_size
        #: the root filesystem of a disk of that size: 3% short of it
        self.root_gb = 0.97 * int(disk_size.rstrip("G"))
        self.has("containerlab", CONTAINERLAB_SAYS.format(
            version=pins["CONTAINERLAB_VERSION"]))
        self.has("oras", ORAS_SAYS.format(version=pins["ORAS_VERSION"]))
        self.has("virt-sysprep")
        self.has("docker")
        self.has("df", df_says(self.root_gb))

    def has(self, name: str, says: str = "", code: int = 0) -> None:
        """Put *name* on the runner: it records its arguments, prints *says*
        and ends with *code*."""
        tool = self.bin / name
        tool.write_text(
            "#!/bin/sh\n"
            f"echo \"{name} $*\" >> '{self.log}'\n"
            f"cat <<'SAYS'\n{says}SAYS\n"
            f"exit {code}\n", encoding="utf-8")
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)

    def lacks(self, name: str) -> None:
        (self.bin / name).unlink()

    def ran(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    @property
    def env(self) -> dict[str, str]:
        return {"PATH": str(self.bin), "TEST_RUNNER_KVM": str(self.kvm)}

    def check(self, *versions: str, disk: str | None = None, cwd=None):
        """Run the script, as the runner would, for *versions* or the pins,
        and for *disk* or the size the config gives."""
        versions = versions or (self.pins["CONTAINERLAB_VERSION"],
                                self.pins["ORAS_VERSION"])
        return subprocess.run(
            [shutil.which("sh"), SCRIPT, *versions, disk or self.disk],
            env=self.env, cwd=cwd, capture_output=True, text=True, timeout=60)

    def make(self, *words: str):
        """Run ``make`` at the top of the repository. ``ssh`` to the runner
        is a shell here, and ``python`` is whatever :meth:`has` put there."""
        return subprocess.run(
            [shutil.which("make"), "-C", REPO, "--no-print-directory", *words,
             "TEST_VM_SSH=sh -c"], env=self.env,
            capture_output=True, text=True, timeout=120)


@pytest.fixture
def runner(tmp_path, pins, disk_size):
    return Runner(tmp_path, pins, disk_size)


def _lines(result) -> list[str]:
    return result.stdout.splitlines()


class TestARunnerWithEverything:

    def test_passes_and_names_each_thing_it_checked(
            self, runner, pins, disk_size):
        result = runner.check()
        assert (result.returncode, result.stderr) == (0, "")
        assert _lines(result) == [
            f"ok       containerlab {pins['CONTAINERLAB_VERSION']}",
            f"ok       oras {pins['ORAS_VERSION']}",
            "ok       virt-sysprep",
            "ok       docker",
            f"ok       disk {disk_size} (/ is {math.ceil(runner.root_gb)}G)",
            f"ok       {runner.kvm}",
        ]

    def test_asks_the_two_pinned_tools_for_their_version(self, runner):
        """And ``df`` for the size of the root filesystem."""
        runner.check()
        assert runner.ran() == ["containerlab version", "oras version",
                                "df -Pk /"]


class TestARunnerFromAnOlderTemplate:

    @pytest.mark.parametrize("tool", ["containerlab", "oras", "virt-sysprep",
                                      "docker"])
    def test_a_missing_tool_fails_it_and_says_how_to_rebuild(self, runner, tool):
        runner.lacks(tool)
        result = runner.check()
        assert result.returncode == 1
        (line,) = [said for said in _lines(result) if said.startswith("MISSING")]
        assert line.startswith(f"MISSING  {tool}: not installed")
        assert "it lacks\na tool the config installs" in result.stderr
        assert "built before the config was what it\nis now" in result.stderr
        assert "test-runner-ubuntu-24.04-base-template" in result.stderr
        assert result.stderr.endswith(REBUILD)

    def test_the_other_checks_are_still_made(self, runner):
        """One run says everything that is missing."""
        runner.lacks("containerlab")
        runner.lacks("docker")
        assert [said.split()[:2] for said in _lines(runner.check())] == [
            ["MISSING", "containerlab:"], ["ok", "oras"],
            ["ok", "virt-sysprep"], ["MISSING", "docker:"],
            ["ok", "disk"], ["ok", str(runner.kvm)]]

    @pytest.mark.parametrize("tool", ["containerlab", "oras"])
    def test_another_version_of_a_pinned_tool_fails_it(self, runner, tool):
        runner.has(tool, SAYS[tool].format(version="0.0.1"))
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

    @pytest.mark.parametrize("installed", [
        "1.3.6-rc.1", "1.3.6+unreleased", "1.3.6-dirty", "1.3.6-12-g9b1fc81",
        "1.3.6~beta", "1.3.6_1"])
    def test_a_prerelease_or_a_development_build_is_another_version(
            self, runner, installed):
        """It passed as the release: the pin was looked for between any two
        characters that are neither a digit nor a dot, and ``-`` and ``+``
        are such."""
        runner.has("oras", ORAS_SAYS.format(version=installed))
        result = runner.check("0.79.0", "1.3.6")
        assert "MISSING  oras 1.3.6: another version" in result.stdout
        assert "ok       containerlab 0.79.0" in result.stdout
        assert result.returncode == 1

    @pytest.mark.parametrize("tool, installed", [
        ("containerlab", "0.79.0-rc1"),
        ("containerlab", "0.79.0+dev"),
        ("containerlab", "v0.79.0"),
        ("oras", "v1.3.6"),
    ])
    def test_so_is_what_either_tool_prints_otherwise(
            self, runner, tool, installed):
        """A leading ``v`` among them: neither tool prints its version so."""
        other = "oras" if tool == "containerlab" else "containerlab"
        runner.has(tool, SAYS[tool].format(version=installed))
        result = runner.check("0.79.0", "1.3.6")
        assert f"MISSING  {tool} " in result.stdout
        assert f"ok       {other} " in result.stdout
        assert result.returncode == 1

    @pytest.mark.parametrize("printed", [
        "(1.3.6)", "1.3.6,", "1.3.6.", "version=1.3.6", "oras/1.3.6",
        "1.3.6\r"])
    def test_the_pin_is_a_word_of_its_own_or_it_is_not_there(
            self, runner, printed):
        runner.has("oras", f"Version: {printed}\n")
        result = runner.check("0.79.0", "1.3.6")
        assert "MISSING  oras 1.3.6: another version" in result.stdout

    @pytest.mark.parametrize("printed", [
        "1.3.6\n", "Version: 1.3.6\n", "Version:        1.3.6\n",
        "oras\t1.3.6\n", "1.3.6 (release)\n", "\n\n   1.3.6   \n\n",
        "a newer version, 1.4.0, is out\nthis is 1.3.6\n"])
    def test_the_pin_as_a_word_is_found_wherever_it_is(self, runner, printed):
        runner.has("oras", printed)
        result = runner.check("0.79.0", "1.3.6")
        assert "ok       oras 1.3.6" in result.stdout
        assert result.returncode == 0

    @pytest.mark.parametrize("pin", [".*", "1.3.?", "[0-9].3.6", "1.3.[0-9]",
                                     "*", "1.3.6|0.0.1"])
    def test_the_pin_is_compared_as_it_is_written_not_as_a_pattern(
            self, runner, pin):
        """It was made into a regular expression with its dots escaped and
        nothing else."""
        result = runner.check("0.79.0", pin)
        assert f"MISSING  oras {pin}: another version" in result.stdout
        assert result.returncode == 1

    def test_a_word_the_tool_prints_is_not_a_pattern_for_files(
            self, runner, tmp_path):
        """Unquoted to be split into words, a ``*`` would become the names
        of the files where the script runs: one named as the pin, here."""
        where = tmp_path / "where-it-runs"
        where.mkdir()
        (where / "1.3.6").touch()
        runner.has("oras", "Version: 0.0.1\nbuilt from * and [0-9].3.6\n")
        result = runner.check("0.79.0", "1.3.6", cwd=where)
        assert "MISSING  oras 1.3.6: another version" in result.stdout

    def test_the_match_needs_no_tool_but_the_shell(self, runner):
        """A comparison of strings: no grep and no sed is run, so no pattern
        is made of the pin."""
        runner.lacks("grep")
        runner.lacks("sed")
        result = runner.check()
        assert (result.returncode, result.stderr) == (0, "")

    def test_a_tool_that_fails_to_say_its_version_fails_it(self, runner, pins):
        runner.has("oras", ORAS_SAYS.format(version=pins["ORAS_VERSION"]), code=1)
        assert runner.check().returncode == 1

    def test_the_versions_to_check_must_be_given(self, runner):
        result = subprocess.run([shutil.which("sh"), SCRIPT], env=runner.env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode != 0
        assert "the containerlab version conf.yml pins" in result.stderr
        assert result.stdout == ""


class TestWhatTheToolsReallyPrint:
    """``CONTAINERLAB_0_79_0`` and ``ORAS_1_3_6``, whole: the banner, its
    colour codes, and every line after the one with the version."""

    @pytest.fixture
    def real(self, runner):
        runner.has("containerlab", CONTAINERLAB_0_79_0)
        runner.has("oras", ORAS_1_3_6)
        return runner

    def test_the_pinned_versions_are_found_in_it(self, real):
        result = real.check("0.79.0", "1.3.6")
        assert (result.returncode, result.stderr) == (0, "")
        assert _lines(result)[:2] == ["ok       containerlab 0.79.0",
                                      "ok       oras 1.3.6"]

    @pytest.mark.parametrize("containerlab, oras", [
        ("0.79", "1.3"),            # the release line, not the release
        ("0.79.1", "1.3.5"),
        ("0.7", "1.26.9"),          # go1.26.9 is not oras 1.26.9
        ("79.0", "3.6"),
        ("0", "1"),
        ("5ae50094", "9b1fc81"),    # a commit cut short
        ("2026", "amd64"),
    ])
    def test_nothing_else_in_it_is_taken_for_a_version(
            self, real, containerlab, oras):
        """``0.79`` was found in the release notes' ``…/rn/0.79/``."""
        result = real.check(containerlab, oras)
        assert _lines(result)[:2] == [
            f"MISSING  containerlab {containerlab}: another version is installed",
            f"MISSING  oras {oras}: another version is installed"]
        assert result.returncode == 1

    def test_the_banner_is_the_one_with_colour_codes(self):
        assert CONTAINERLAB_0_79_0.count("\x1b[38;2;0;201;255m") == 9
        assert CONTAINERLAB_0_79_0.count("\x1b[0m") == 9
        assert CONTAINERLAB_0_79_0.splitlines()[5:] == [
            "",
            "    version: 0.79.0",
            "     commit: 5ae50094a",
            "       date: 2026-08-21T12:00:52Z",
            "     source: https://github.com/srl-labs/containerlab",
            " rel. notes: https://containerlab.dev/rn/0.79/"]


class TestTheRunnersDisk:
    """A VM keeps the disk it was cloned with. A runner from a template
    built while the config gave 60G passed the check, and ``virt-clone``
    then refused a 40 GB clone in the middle of a tier, for the room."""

    def test_a_100g_runner_passes(self, runner):
        runner.has("df", df_says(97))
        result = runner.check(disk="100G")
        assert (result.returncode, result.stderr) == (0, "")
        assert "ok       disk 100G (/ is 97G)" in _lines(result)

    def test_a_58g_root_fails_naming_the_size_and_the_rebuild(self, runner):
        runner.has("df", df_says(58))
        result = runner.check(disk="100G")
        assert result.returncode == 1
        (line,) = [said for said in _lines(result) if said.startswith("MISSING")]
        assert line == "MISSING  disk 100G: / is 58G"
        assert "or its disk is\nsmaller than the config gives it" in result.stderr
        assert "test-runner-ubuntu-24.04-base-template" in result.stderr
        assert result.stderr.endswith(REBUILD)

    @pytest.mark.parametrize("root_gb, passes", [
        (97, True), (100, True), (250, True),
        (90, True),         # a tenth short, and no more
        (89.99, False),
        (60, False),        # the 60G disk, were none of it lost
        (57.1, False), (0.5, False),
    ])
    def test_the_root_may_be_a_tenth_short_of_the_disk(
            self, runner, root_gb, passes):
        runner.has("df", df_says(root_gb))
        result = runner.check(disk="100G")
        assert (result.returncode == 0) is passes
        assert ("ok       disk 100G" in result.stdout) is passes
        assert ("MISSING  disk 100G" in result.stdout) is not passes

    @pytest.mark.parametrize("disk, root_gb, passes", [
        ("60G", 58, True), ("20G", 18.6, True), ("20G", 17.9, False),
        ("200G", 97, False), ("108G", 97, False), ("107G", 97, True),
    ])
    def test_it_is_the_size_it_is_given_that_it_is_held_to(
            self, runner, disk, root_gb, passes):
        """The last is what the slack lets through: a disk raised by less
        than a tenth of what the runner has."""
        runner.has("df", df_says(root_gb))
        assert (runner.check(disk=disk).returncode == 0) is passes

    @pytest.mark.parametrize("root_gb, said", [
        (57.1, "/ is 58G"), (58, "/ is 58G"), (96.4, "/ is 97G")])
    def test_the_size_is_said_as_df_h_says_it(self, runner, root_gb, said):
        """Rounded up to a whole GB."""
        runner.has("df", df_says(root_gb))
        assert said in runner.check(disk="100G").stdout

    def test_the_size_the_config_gives_passes_on_a_runner_of_that_size(
            self, runner, disk_size):
        result = runner.check()
        assert result.returncode == 0
        assert f"ok       disk {disk_size} " in result.stdout

    def test_the_other_checks_are_still_made_and_said_once(self, runner):
        """A small disk and a missing tool are one rebuild."""
        runner.has("df", df_says(58))
        runner.lacks("oras")
        result = runner.check(disk="100G")
        assert [said.split()[:2] for said in _lines(result)] == [
            ["ok", "containerlab"], ["MISSING", "oras:"],
            ["ok", "virt-sysprep"], ["ok", "docker"],
            ["MISSING", "disk"], ["ok", str(runner.kvm)]]
        assert result.stderr.count("make test-vm-up rebuild=1") == 1

    @pytest.mark.parametrize("says, code", [
        ("", 0), ("", 1),
        ("Filesystem     1024-blocks    Used Available Capacity Mounted on\n", 0),
        ("Filesystem 1024-blocks Used\n/dev/vda1 lots 1 2 3% /\n", 0),
        ("Filesystem 1024-blocks Used\n/dev/vda1\n", 0),
    ], ids=["nothing", "it-fails", "the-header-alone", "no-number", "no-size"])
    def test_a_df_that_gives_no_size_fails_it_and_does_not_blame_the_template(
            self, runner, says, code):
        runner.has("df", says, code=code)
        result = runner.check(disk="100G")
        assert result.returncode == 1
        assert "MISSING  disk 100G: df did not give the size of /" \
            in _lines(result)
        assert "could not be read: `df -Pk /`" in result.stderr
        assert "rebuild=1" not in result.stderr

    @pytest.mark.parametrize("disk", ["100", "100GB", "G", "big", "1e2G",
                                      "100g", "-5G", "100 G", "100M",
                                      "0100G", "0G"])
    def test_the_size_is_given_as_the_config_has_it(self, runner, disk):
        result = runner.check(disk=disk)
        assert result.returncode == 2
        assert result.stdout == ""
        assert result.stderr == (
            "check-tools.sh: the disk size is given as conf.yml has it, a "
            f"number of GB and a G (100G), not: {disk}\n")
        assert runner.ran() == []

    def test_the_size_must_be_given(self, runner):
        result = subprocess.run(
            [shutil.which("sh"), SCRIPT, "0.79.0", "1.3.6"], env=runner.env,
            capture_output=True, text=True, timeout=60)
        assert result.returncode != 0
        assert "the disk_size conf.yml gives the runner" in result.stderr
        assert result.stdout == ""


class TestARunnerWithNoKvm:

    def test_fails_and_blames_the_host_not_the_template(self, runner):
        runner.kvm.unlink()
        result = runner.check()
        assert result.returncode == 1
        assert f"MISSING  {runner.kvm}" in result.stdout
        assert "nested virtualization is off" in result.stderr
        assert "rebuild=1" not in result.stderr

    def test_it_is_said_beside_a_small_disk_each_in_its_own_words(self, runner):
        runner.kvm.unlink()
        runner.has("df", df_says(58))
        result = runner.check(disk="100G")
        assert result.returncode == 1
        assert [said.split()[0] for said in _lines(result)][-2:] == [
            "MISSING", "MISSING"]
        rebuild, kvm = result.stderr.split(REBUILD)
        assert "smaller than the config gives it" in rebuild
        assert "nested virtualization is off" in kvm
        assert "nested virtualization" not in rebuild


class TestTheVersionsTheConfigPins:
    """The Makefile reads them from the config; the check is given them."""

    def test_they_are_versions_and_a_sha256(self, pins):
        assert sorted(pins) == ["CONTAINERLAB_VERSION", "ORAS_SHA256",
                                "ORAS_VERSION"]
        for name in ("CONTAINERLAB_VERSION", "ORAS_VERSION"):
            assert pins[name].replace(".", "").isdigit() and "." in pins[name]
        assert len(pins["ORAS_SHA256"]) == 64
        assert int(pins["ORAS_SHA256"], 16) >= 0

    def test_the_disk_is_a_number_of_gb(self, disk_size):
        assert re.fullmatch(r"[1-9][0-9]*G", disk_size)

    def test_make_hands_the_check_the_pinned_versions(
            self, runner, pins, disk_size):
        """And the disk, after them."""
        result = runner.make("-n", "test-vm-check")
        assert result.returncode == 0, result.stderr
        assert _lines(result) == [
            f"sh -c 'sh -s -- {pins['CONTAINERLAB_VERSION']} "
            f"{pins['ORAS_VERSION']} {disk_size}' "
            "< data/dev/test-runner/check-tools.sh"]


    def test_make_reads_them_from_the_config_it_is_given(
            self, runner, pins, disk_size, tmp_path):
        """Not from itself: another config, other values. A commented-out
        size above the real one is not the size."""
        with open(os.path.join(RUNNER, "conf.yml"), encoding="utf-8") as conf:
            text = conf.read()
        for old, new in [
                (f"CONTAINERLAB_VERSION={pins['CONTAINERLAB_VERSION']}\n",
                 "CONTAINERLAB_VERSION=0.80.1\n"),
                (f"ORAS_VERSION={pins['ORAS_VERSION']}\n", "ORAS_VERSION=1.4.0\n"),
                (f"    disk_size: {disk_size}\n",
                 "    # disk_size: 60G\n    disk_size: 64G\n")]:
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        other = tmp_path / "conf.yml"
        other.write_text(text, encoding="utf-8")
        result = runner.make("-n", "test-vm-check", f"TEST_VM_CONF={other}")
        assert result.returncode == 0, result.stderr
        assert _lines(result) == [
            "sh -c 'sh -s -- 0.80.1 1.4.0 64G' "
            "< data/dev/test-runner/check-tools.sh"]


class TestMakeTestVmUp:

    PROVISION = ("python src/boxman/scripts/app.py --conf "
                 "data/dev/test-runner/conf.yml provision")

    def test_provisions_then_checks_the_runner(self, runner, pins):
        runner.has("python")
        result = runner.make("test-vm-up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert runner.ran() == [self.PROVISION, "containerlab version",
                                "oras version", "df -Pk /"]
        assert f"ok       oras {pins['ORAS_VERSION']}" in result.stdout

    def test_fails_when_the_runner_lacks_a_tool(self, runner):
        runner.has("python")
        runner.lacks("oras")
        result = runner.make("test-vm-up")
        assert result.returncode != 0
        assert "MISSING  oras: not installed" in result.stdout
        assert REBUILD in result.stderr

    def test_fails_when_the_runner_has_the_disk_of_an_older_template(
            self, runner, disk_size):
        """The size the check is given is the config's, read by make."""
        runner.has("python")
        runner.has("df", df_says(0.58 * int(disk_size.rstrip("G"))))
        result = runner.make("test-vm-up")
        assert result.returncode != 0
        assert f"MISSING  disk {disk_size}: / is " in result.stdout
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
