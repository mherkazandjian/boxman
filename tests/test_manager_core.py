"""
Unit tests for selected BoxmanManager core methods.

Targets the pure / easily isolated methods of the 4122-LOC manager.py:
  - ``_canonical_runtime_name`` (static)
  - ``collect_workdirs`` (config-only, no I/O beyond path resolution)
  - ``fetch_value`` (classmethod — env/file/literal resolution)
  - ``get_global_authorized_keys`` (uses fetch_value)
  - ``runtime`` / ``runtime_instance`` / ``get_provider_config_with_runtime``

Also covers ``boxman.providers.merge_provider_configs`` (sudo-lists
merging), the single provider-config merge used by the CLI and manager.

The orchestration surface (provision, up, down, snapshot_*, etc.) is
left to integration tests.

Part of Phase 1.2 of the review plan
(see /home/mher/.claude/plans/check-the-claude-dir-fizzy-hearth.md).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from boxman.exceptions import ConfigError, ProvisionError
from boxman.manager import BoxmanManager
from boxman.providers import merge_provider_configs

pytestmark = pytest.mark.unit


@pytest.fixture
def mgr(tmp_path: Path) -> BoxmanManager:
    """A BoxmanManager constructed with no config file, so it doesn't trigger
    any config-loading side effects."""
    with patch("boxman.manager.BoxmanCache"):
        return BoxmanManager()


class TestMergeProviderConfigs:
    """
    Scalar keys: local wins over global (dict.update).
    sudo_skip_commands / force_sudo_commands: per-command local-wins merge.
    """

    def test_scalars_local_overrides_global(self):
        merged = merge_provider_configs(
            {"uri": "qemu:///system", "use_sudo": True},
            {"use_sudo": False},
        )
        assert merged["uri"] == "qemu:///system"
        assert merged["use_sudo"] is False

    def test_empty_configs_yield_empty_sudo_lists(self):
        merged = merge_provider_configs({}, {})
        assert merged["sudo_skip_commands"] == []
        assert merged["force_sudo_commands"] == []

    def test_sudo_lists_union(self):
        merged = merge_provider_configs(
            {"sudo_skip_commands": ["ls"], "force_sudo_commands": ["virsh"]},
            {"sudo_skip_commands": ["cat"], "force_sudo_commands": ["virt-install"]},
        )
        assert merged["sudo_skip_commands"] == ["cat", "ls"]
        assert merged["force_sudo_commands"] == ["virsh", "virt-install"]

    def test_local_skip_wins_over_global_force(self):
        merged = merge_provider_configs(
            {"force_sudo_commands": ["virsh"]},
            {"sudo_skip_commands": ["virsh"]},
        )
        assert "virsh" in merged["sudo_skip_commands"]
        assert "virsh" not in merged["force_sudo_commands"]

    def test_local_force_wins_over_global_skip(self):
        merged = merge_provider_configs(
            {"sudo_skip_commands": ["virsh"]},
            {"force_sudo_commands": ["virsh"]},
        )
        assert "virsh" in merged["force_sudo_commands"]
        assert "virsh" not in merged["sudo_skip_commands"]

    def test_does_not_mutate_inputs(self):
        g = {"sudo_skip_commands": ["ls"]}
        local = {"sudo_skip_commands": ["cat"]}
        merge_provider_configs(g, local)
        assert g == {"sudo_skip_commands": ["ls"]}
        assert local == {"sudo_skip_commands": ["cat"]}


class TestCanonicalRuntimeName:

    def test_none_returns_none(self):
        assert BoxmanManager._canonical_runtime_name(None) is None

    def test_empty_returns_empty(self):
        assert BoxmanManager._canonical_runtime_name("") == ""

    def test_docker_and_docker_compose_collapse(self):
        assert BoxmanManager._canonical_runtime_name("docker") == "docker-compose"
        assert BoxmanManager._canonical_runtime_name("docker-compose") == "docker-compose"

    def test_case_insensitive(self):
        assert BoxmanManager._canonical_runtime_name("  DOCKER  ") == "docker-compose"

    def test_local_untouched(self):
        assert BoxmanManager._canonical_runtime_name("local") == "local"

    def test_unknown_preserved(self):
        assert BoxmanManager._canonical_runtime_name("aws-magic") == "aws-magic"


class TestCollectWorkdirs:

    def test_empty_config_returns_empty(self, mgr: BoxmanManager):
        mgr.config = None
        assert mgr.collect_workdirs() == []

    def test_workspace_path_included(self, mgr: BoxmanManager, tmp_path: Path):
        mgr.config = {"workspace": {"path": str(tmp_path)}}
        assert str(tmp_path) in mgr.collect_workdirs()

    def test_cluster_workdirs_included(self, mgr: BoxmanManager, tmp_path: Path):
        c1 = tmp_path / "c1"
        c2 = tmp_path / "c2"
        mgr.config = {
            "clusters": {
                "a": {"workdir": str(c1)},
                "b": {"workdir": str(c2)},
            }
        }
        out = mgr.collect_workdirs()
        assert str(c1) in out
        assert str(c2) in out

    def test_template_workdir_or_default(self, mgr: BoxmanManager, tmp_path: Path):
        tpl_wd = tmp_path / "my-tpl"
        mgr.config = {
            "templates": {
                "a": {"workdir": str(tpl_wd)},
                "b": {},  # should fall back to default ~/boxman-templates
            }
        }
        out = mgr.collect_workdirs()
        assert str(tpl_wd) in out
        assert any("boxman-templates" in p for p in out)

    def test_deduplicates_and_sorts(self, mgr: BoxmanManager, tmp_path: Path):
        shared = str(tmp_path / "shared")
        mgr.config = {
            "workspace": {"path": shared},
            "clusters": {
                "a": {"workdir": shared},
                "b": {"workdir": shared},
            },
        }
        out = mgr.collect_workdirs()
        assert out == sorted(set(out))
        assert out.count(shared) == 1


class TestFetchValue:

    def test_literal_string_returned_unchanged(self):
        assert BoxmanManager.fetch_value("just-a-literal-string") == "just-a-literal-string"

    def test_env_placeholder_resolved(self, monkeypatch):
        monkeypatch.setenv("BOXMAN_TEST_KEY", "value-from-env")
        assert BoxmanManager.fetch_value("${env:BOXMAN_TEST_KEY}") == "value-from-env"

    def test_env_missing_raises_value_error(self, monkeypatch):
        monkeypatch.delenv("BOXMAN_TEST_MISSING", raising=False)
        with pytest.raises(ValueError, match="is not set"):
            BoxmanManager.fetch_value("${env:BOXMAN_TEST_MISSING}")

    def test_file_scheme_reads_contents(self, tmp_path: Path):
        f = tmp_path / "key.pub"
        f.write_text("ssh-ed25519 AAAA... user@host\n")
        out = BoxmanManager.fetch_value(f"file://{f}")
        assert out == "ssh-ed25519 AAAA... user@host"   # trailing \n stripped

    def test_file_scheme_missing_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            BoxmanManager.fetch_value(f"file://{tmp_path / 'nope'}")

    def test_non_string_returned_as_is(self):
        assert BoxmanManager.fetch_value(42) == 42
        assert BoxmanManager.fetch_value(None) is None


class TestGetGlobalAuthorizedKeys:

    def test_empty_when_no_app_config(self, mgr: BoxmanManager):
        mgr.app_config = None
        assert mgr.get_global_authorized_keys() == []

    def test_empty_when_section_missing(self, mgr: BoxmanManager):
        mgr.app_config = {}
        assert mgr.get_global_authorized_keys() == []

    def test_literal_key_passed_through(self, mgr: BoxmanManager):
        mgr.app_config = {"ssh": {"authorized_keys": ["ssh-ed25519 AAA user@host"]}}
        assert mgr.get_global_authorized_keys() == ["ssh-ed25519 AAA user@host"]

    def test_env_placeholder_resolved(self, mgr: BoxmanManager, monkeypatch):
        monkeypatch.setenv("BOXMAN_SSH_PUBKEY", "ssh-ed25519 env-key user@host")
        mgr.app_config = {"ssh": {"authorized_keys": ["${env:BOXMAN_SSH_PUBKEY}"]}}
        assert mgr.get_global_authorized_keys() == ["ssh-ed25519 env-key user@host"]

    def test_file_reference_resolved(self, mgr: BoxmanManager, tmp_path: Path):
        pub = tmp_path / "id.pub"
        pub.write_text("ssh-ed25519 file-key user@host\n")
        mgr.app_config = {"ssh": {"authorized_keys": [f"file://{pub}"]}}
        assert mgr.get_global_authorized_keys() == ["ssh-ed25519 file-key user@host"]

    def test_unresolvable_entries_are_skipped_with_warning(
        self, mgr: BoxmanManager, captured_logs, monkeypatch
    ):
        monkeypatch.delenv("BOXMAN_MISSING_X", raising=False)
        mgr.app_config = {"ssh": {"authorized_keys": [
            "ssh-ed25519 present user@host",
            "${env:BOXMAN_MISSING_X}",
        ]}}
        keys = mgr.get_global_authorized_keys()
        assert keys == ["ssh-ed25519 present user@host"]
        assert any(
            "skipping unresolvable SSH key entry" in rec.message
            for rec in captured_logs.records
        )


class TestWriteGlobalAuthorizedKeysFile:

    def test_writes_one_key_per_line(self, mgr: BoxmanManager, tmp_path: Path):
        mgr.app_config = {"ssh": {"authorized_keys": [
            "ssh-ed25519 AAAA a@host", "ssh-ed25519 BBBB b@host",
        ]}}
        target = tmp_path / "ssh" / "global_authorized_keys"
        mgr.write_global_authorized_keys_file(str(target))
        lines = target.read_text().splitlines()
        assert lines == ["ssh-ed25519 AAAA a@host", "ssh-ed25519 BBBB b@host"]

    def test_skips_write_when_no_keys(self, mgr: BoxmanManager, tmp_path: Path):
        mgr.app_config = None
        target = tmp_path / "ssh" / "out"
        mgr.write_global_authorized_keys_file(str(target))
        assert not target.exists()


class TestRuntimeProperty:

    def test_default_runtime_is_local(self, mgr: BoxmanManager):
        assert mgr.runtime == "local"

    def test_setting_runtime_resets_instance(self, mgr: BoxmanManager):
        # access instance once so it's cached
        rt1 = mgr.runtime_instance
        mgr.runtime = "docker-compose"
        rt2 = mgr.runtime_instance
        assert rt1 is not rt2
        assert rt2.name == "docker-compose"


class TestGetProviderConfigWithRuntime:

    def test_injects_runtime_key_via_factory(self, mgr: BoxmanManager):
        mgr.runtime = "local"
        enriched = mgr.get_provider_config_with_runtime({"uri": "qemu:///system"})
        assert enriched["runtime"] == "local"
        assert enriched["uri"] == "qemu:///system"

    def test_docker_compose_runtime_injects_correctly(self, mgr: BoxmanManager):
        mgr.runtime = "docker-compose"
        enriched = mgr.get_provider_config_with_runtime({"uri": "qemu:///system"})
        assert enriched["runtime"] == "docker-compose"


class TestCheckTemplatesForClusters:
    """
    Regression for the recovery path when a template's libvirt domain
    exists but its backing qcow2 has been deleted. The check must
    detect this and rebuild the template with ``force=True`` so that
    cloudinit.create_template's destroy+undefine path runs.
    """

    @staticmethod
    def _mgr_with_template(tmp_path: Path):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        with _patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'templates': {
                'tpl1': {
                    'name': 'rocky-template',
                    'image': 'file:///tmp/x.qcow2',
                },
            },
            'clusters': {
                'cluster_1': {
                    'workdir': str(tmp_path),
                    'base_image': 'rocky-template',
                    'vms': {'node01': {}},
                },
            },
        }
        m._provider = MagicMock()
        m._provider.provider_config = {}
        return m

    def test_broken_template_triggers_force_rebuild(self, tmp_path: Path):
        """Domain exists + disks missing → rebuild via force=True."""
        from unittest.mock import patch as _patch
        m = self._mgr_with_template(tmp_path)
        m._provider.vm_exists.return_value = True
        m._provider.template_disks_present.return_value = False

        captured: list = []

        def fake_impl(*args, **kwargs):
            captured.append((args, kwargs))
            return []          # no template failed to build

        with _patch.object(m, '_create_templates_impl', side_effect=fake_impl):
            ok = m.ensure_templates_exist()
        assert ok is True
        # Exactly one call — for the broken template — with force=True
        assert len(captured) == 1
        _args, kwargs = captured[0]
        assert kwargs.get('force') is True
        assert kwargs.get('requested') == ['tpl1']

    def test_healthy_template_skips_rebuild(self, tmp_path: Path):
        from unittest.mock import patch as _patch
        m = self._mgr_with_template(tmp_path)
        m._provider.vm_exists.return_value = True
        m._provider.template_disks_present.return_value = True
        with _patch.object(m, '_create_templates_impl') as impl:
            ok = m.ensure_templates_exist()
        assert ok is True
        impl.assert_not_called()

    def test_missing_template_force_false(self, tmp_path: Path):
        """Domain absent → rebuild via the regular force=False path."""
        from unittest.mock import patch as _patch
        m = self._mgr_with_template(tmp_path)
        m._provider.vm_exists.return_value = False  # not registered
        captured: list = []
        with _patch.object(m, '_create_templates_impl',
                           side_effect=lambda *a, **kw: (captured.append(kw), [])[1]):
            ok = m.ensure_templates_exist()
        assert ok is True
        assert len(captured) == 1
        assert captured[0].get('force') is False
        assert captured[0].get('requested') == ['tpl1']


class TestOneTemplatesErrorDoesNotEndTheRun:
    """
    #238: around create_template, _create_templates_impl caught only
    ValueError. A PermissionError while writing the cloud-init seed ended
    the run as a traceback, without the failure summary, and the other
    requested templates were never tried.
    """

    def test_an_os_error_fails_that_template_and_the_next_is_built(
            self, tmp_path: Path):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        with _patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'provider': {'libvirt': {'uri': 'qemu:///system',
                                     'use_sudo': False}},
            'templates': {
                name: {'name': name, 'image': str(tmp_path / 'base.qcow2'),
                       'workdir': str(tmp_path / 'templates')}
                for name in ('one', 'two')
            },
        }
        m.app_config = {'cache': {'enabled': False}}
        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="")
        built: list = []

        def create_template(template, force=False):
            built.append(template.template_name)
            if template.template_name == 'one':
                raise PermissionError(
                    13, "Permission denied", "nocloud/user-data")
            return True

        with _patch("boxman.manager_parts.images.VirshCommand",
                    return_value=virsh), \
             _patch.object(m, "_ensure_writable_dir"), \
             _patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
                    "create_template", create_template):
            failed = m._create_templates_impl()

        assert failed == ['one']
        assert built == ['one', 'two']

    @staticmethod
    def _two_templates(tmp_path: Path, **one):
        from unittest.mock import patch as _patch
        with _patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'provider': {'libvirt': {'uri': 'qemu:///system',
                                     'use_sudo': False}},
            'templates': {
                name: {'name': name, 'image': str(tmp_path / 'base.qcow2'),
                       'workdir': str(tmp_path / 'templates'),
                       **(one if name == 'one' else {})}
                for name in ('one', 'two')
            },
        }
        m.app_config = {'cache': {'enabled': False}}
        return m

    def _run(self, m, ensure_writable_dir=None):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="")
        built: list = []

        def create_template(template, force=False):
            built.append(template.template_name)
            return True

        with _patch("boxman.manager_parts.images.VirshCommand",
                    return_value=virsh), \
             _patch.object(m, "_ensure_writable_dir",
                           side_effect=ensure_writable_dir), \
             _patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
                    "create_template", create_template):
            return m._create_templates_impl(), built

    def test_a_directory_it_cannot_prepare_fails_only_that_template(
            self, tmp_path: Path):
        """From the review of #238: the directories were prepared outside
        the per-template catch."""
        m = self._two_templates(tmp_path)

        def ensure(path, **_kwargs):
            if path.endswith('/one'):
                raise PermissionError(13, "Permission denied", path)

        failed, built = self._run(m, ensure)
        assert failed == ['one']
        assert built == ['two']

    def test_an_existing_template_that_fails_before_its_build_is_kept(
            self, tmp_path: Path):
        """A failure while preparing a template that already exists (with
        --force) happens before anything of it is touched, and says so --
        the build's own message never gets to run."""
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        m = self._two_templates(tmp_path)
        m.logger = MagicMock()
        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="one\ntwo\n")

        def ensure(path, **_kwargs):
            if path.endswith('/one'):
                raise PermissionError(13, "Permission denied", path)

        with _patch("boxman.manager_parts.images.VirshCommand",
                    return_value=virsh), \
             _patch.object(m, "_ensure_writable_dir", side_effect=ensure), \
             _patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
                    "create_template", lambda template, force=False: True):
            failed = m._create_templates_impl(force=True)
        assert failed == ['one']
        errors = [c.args[0] for c in m.logger.error.call_args_list]
        assert "the existing template 'one' was left as it was" in errors

    def test_an_error_from_inside_the_build_is_not_called_kept(
            self, tmp_path: Path):
        """Once the build began, only it knows whether the old template
        survived; the loop does not claim it did."""
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        m = self._two_templates(tmp_path)
        m.logger = MagicMock()
        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="one\ntwo\n")

        def create_template(template, force=False):
            if template.template_name == 'one':
                raise OSError(5, "Input/output error")
            return True

        with _patch("boxman.manager_parts.images.VirshCommand",
                    return_value=virsh), \
             _patch.object(m, "_ensure_writable_dir"), \
             _patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
                    "create_template", create_template):
            failed = m._create_templates_impl(force=True)
        assert failed == ['one']
        assert not any("left as it was" in c.args[0]
                       for c in m.logger.error.call_args_list)

    def test_a_new_template_that_fails_before_its_build_claims_no_old_one(
            self, tmp_path: Path):
        from unittest.mock import MagicMock
        m = self._two_templates(tmp_path)
        m.logger = MagicMock()

        def ensure(path, **_kwargs):
            if path.endswith('/one'):
                raise PermissionError(13, "Permission denied", path)

        failed, built = self._run(m, ensure)
        assert failed == ['one']
        assert not any("left as it was" in c.args[0]
                       for c in m.logger.error.call_args_list)

    def test_a_bad_value_in_the_template_block_fails_only_that_template(
            self, tmp_path: Path):
        """From the review of #238: the constructor, which refuses a bad
        timeout, ran outside the per-template catch too."""
        m = self._two_templates(tmp_path, cloudinit_agent_timeout='soon')
        failed, built = self._run(m)
        assert failed == ['one']
        assert built == ['two']


class TestATemplateWhoseCloudInitWasNotSeenToFinish:
    """
    A template whose ``cloudinit_done_marker`` was not seen fails with a
    TemplateError saying what was waited for, for how long, and which
    timeout to raise. That template fails, the others are still built, and
    the run ends on that reason -- never on "created successfully", and
    ``up`` does not go on to clone from it.
    """

    REASON = ("the cloud-init done marker /var/log/done was not seen in "
              "311s: the guest agent still refused guest-exec, which the "
              "template's cloud-init has to allow before the marker can be "
              "read; raise cloudinit_done_timeout (now 120s) if this "
              "template's cloud-init needs longer")

    @classmethod
    def _building(cls, failing: str, built: list):
        """Stand-ins for the steps that touch libvirt or the template
        directories, with *failing*'s cloud-init not seen to finish."""
        from contextlib import ExitStack
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        from boxman.exceptions import TemplateError

        unseen = TemplateError(cls.REASON)

        def create_template(template, force=False):
            built.append(template.template_name)
            if template.template_name == failing:
                raise unseen
            return True

        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="")
        stack = ExitStack()
        stack.enter_context(_patch(
            "boxman.manager_parts.images.VirshCommand", return_value=virsh))
        stack.enter_context(_patch(
            "boxman.manager_parts.images.ImagesMixin._ensure_writable_dir"))
        stack.enter_context(_patch(
            "boxman.providers.libvirt.cloudinit.CloudInitTemplate."
            "create_template", create_template))
        return stack, unseen

    def test_create_templates_ends_on_the_reason_and_builds_the_others(
            self, tmp_path: Path):
        import types

        from boxman.exceptions import TemplateError
        m = TestOneTemplatesErrorDoesNotEndTheRun._two_templates(tmp_path)
        built: list = []
        stack, unseen = self._building('one', built)
        with stack, pytest.raises(TemplateError) as failed:
            m.create_templates(
                types.SimpleNamespace(template_names=None, force=False))
        assert str(failed.value) == (
            f"1 template(s) could not be created: one ({self.REASON})")
        assert failed.value.__cause__ is unseen
        assert built == ['one', 'two']

    def test_up_does_not_clone_from_it(self, tmp_path: Path):
        # up, provision and update clone only once ensure_templates_exist
        # says every template is there
        m = TestCheckTemplatesForClusters._mgr_with_template(tmp_path)
        m._provider.vm_exists.return_value = False
        m.app_config = {'cache': {'enabled': False}}
        built: list = []
        stack, _unseen = self._building('rocky-template', built)
        with stack:
            assert m.ensure_templates_exist() is False
        assert built == ['rocky-template']

    def test_the_command_exits_2_on_that_line(
            self, tmp_path: Path, captured_logs):
        import logging

        import yaml

        from conftest import _run_cli
        conf = tmp_path / "conf.yml"
        conf.write_text(yaml.safe_dump({
            'version': '1.0',
            'project': 'demo',
            'provider': {'libvirt': {'uri': 'qemu:///system',
                                     'use_sudo': False}},
            'templates': {'one': {
                'name': 'one', 'image': str(tmp_path / 'base.qcow2'),
                'workdir': str(tmp_path / 'templates')}},
            'clusters': {'cluster_1': {
                'base_image': 'one', 'workdir': str(tmp_path / 'ws'),
                'vms': {'node01': {}}}},
        }))
        built: list = []
        stack, _unseen = self._building('one', built)
        with stack, patch("boxman.manager.BoxmanCache"), \
                patch("boxman.scripts.app.load_boxman_config",
                      return_value={'runtime': 'local',
                                    'cache': {'enabled': False}}):
            code = _run_cli(["--conf", str(conf), "create-templates"])

        assert code == 2
        errors = [r.getMessage() for r in captured_logs.records
                  if r.levelno == logging.ERROR]
        assert errors[-1] == (
            f"1 template(s) could not be created: one ({self.REASON})")
        assert not any("created successfully" in r.getMessage()
                       for r in captured_logs.records)


class TestPreparingTheTemplateDirKeepsTheOldTemplate:
    """
    From the review of #238: before create_template ran, the manager swept
    the template's directory for foreign-owned build artifacts and unlinked
    a stale ``seed.iso`` -- the old template's seed, which a failed rebuild
    then had no way to restore. The directory is now only made usable.
    """

    @staticmethod
    def _manager(tmp_path: Path, **more):
        from unittest.mock import patch as _patch
        with _patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'provider': {'libvirt': {'uri': 'qemu:///system',
                                     'use_sudo': False}},
            'templates': {'one': {'name': 'one',
                                  'image': str(tmp_path / 'base.qcow2'),
                                  'workdir': str(tmp_path / 'templates')},
                          **more},
        }
        m.app_config = {'cache': {'enabled': False}}
        return m

    @staticmethod
    def _run(m, create_template, take_ownership, foreign=False):
        import os
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        virsh = MagicMock()
        virsh.execute.return_value = MagicMock(ok=True, stdout="one\ntwo\n")
        uid = os.getuid() + (1 if foreign else 0)
        with _patch("boxman.manager_parts.images.VirshCommand",
                    return_value=virsh), \
             _patch("boxman.manager_parts.images.os.getuid",
                    return_value=uid), \
             _patch.object(m, "_take_ownership", take_ownership), \
             _patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
                    "create_template", create_template):
            return m._create_templates_impl(force=True)

    def test_a_foreign_owned_old_seed_is_still_there_for_the_build(
            self, tmp_path: Path):
        from unittest.mock import MagicMock
        m = self._manager(tmp_path)
        template_dir = tmp_path / 'templates' / 'one'
        template_dir.mkdir(parents=True)
        seed = template_dir / 'seed.iso'
        seed.write_bytes(b"the old template's seed")
        seen: list = []

        def create_template(template, force=False):
            seen.append(seed.exists())
            return False   # the rebuild fails: the old template must be whole

        failed = self._run(m, create_template,
                           MagicMock(return_value=MagicMock(ok=True)),
                           foreign=True)
        assert failed == ['one']
        assert seen == [True]
        assert seed.read_bytes() == b"the old template's seed"

    def test_another_templates_workdir_does_not_sweep_this_ones_seed(
            self, tmp_path: Path):
        """From round 2 of the review: workdirs may nest, and a template
        whose workdir is another's directory swept that directory as its
        root, removing the other's old seed."""
        from unittest.mock import MagicMock
        nested = str(tmp_path / 'templates' / 'one')
        m = self._manager(tmp_path, two={
            'name': 'two', 'image': str(tmp_path / 'base.qcow2'),
            'workdir': nested})
        template_dir = tmp_path / 'templates' / 'one'
        template_dir.mkdir(parents=True)
        seed = template_dir / 'seed.iso'
        seed.write_bytes(b"one's old seed")
        seen: list = []

        def create_template(template, force=False):
            seen.append(seed.exists())
            return False

        self._run(m, create_template,
                  MagicMock(return_value=MagicMock(ok=True)), foreign=True)
        assert seen == [True, True]
        assert seed.read_bytes() == b"one's old seed"

    def test_a_seed_dir_it_cannot_write_is_made_writable_not_emptied(
            self, tmp_path: Path):
        """Seed files are replaced, which needs a writable ``nocloud/``; one
        left unwritable by an earlier build has the directory itself
        repaired, as the sweep used to do for a foreign-owned one."""
        from unittest.mock import MagicMock
        m = self._manager(tmp_path)
        nocloud = tmp_path / 'templates' / 'one' / 'nocloud'
        nocloud.mkdir(parents=True)
        (nocloud / 'user-data').write_text("old\n")
        nocloud.chmod(0o555)
        take = MagicMock(return_value=MagicMock(ok=True))
        try:
            # everything looks foreign-owned: the repair still touches the
            # directory alone, never what is in it
            self._run(m, lambda template, force=False: True, take,
                      foreign=True)
        finally:
            nocloud.chmod(0o755)
        targets = [c.args[0] for c in take.call_args_list]
        assert str(nocloud) in targets
        assert str(nocloud / 'user-data') not in targets
        assert (nocloud / 'user-data').read_text() == "old\n"


class TestCloneVmsExitCodeGuard:
    """
    Regression: a failed clone subprocess used to leave provision running
    on past the failure — configure/start/wait-for-IP then ran against
    VMs that were never defined and the wait-for-IP loop looked like a
    hang. clone_vms must now raise after joining if any subprocess
    exited non-zero.
    """

    def _mgr_with_one_vm(self, tmp_path: Path):
        with patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'clusters': {
                'cluster_1': {
                    'workdir': str(tmp_path),
                    'base_image': 'tpl',
                    'vms': {'node01': {}},
                },
            },
        }
        # provider must expose provider_config (referenced by storage-pool helper)
        from unittest.mock import MagicMock
        m._provider = MagicMock()
        m._provider.provider_config = {}
        return m

    def test_raises_when_clone_subprocess_fails(self, tmp_path: Path):
        # clone now goes through the shared _run_parallel helper (bounded
        # fan-out), so the failure arrives as its failures dict and surfaces
        # as a typed ProvisionError rather than a bare RuntimeError
        from unittest.mock import patch as _patch
        m = self._mgr_with_one_vm(tmp_path)
        failures = {'bprj__demo__bprj_cluster_1_node01': 'worker exited with code 1'}
        with _patch.object(m, '_ensure_libvirt_storage_pool'), \
             _patch.object(m, '_run_parallel', return_value=({}, failures)):
            with pytest.raises(ProvisionError, match="clone failed for 1 VM"):
                m.clone_vms()

    def test_no_raise_when_all_clones_succeed(self, tmp_path: Path):
        from unittest.mock import patch as _patch
        m = self._mgr_with_one_vm(tmp_path)
        with _patch.object(m, '_ensure_libvirt_storage_pool'), \
             _patch.object(m, '_run_parallel', return_value=({}, {})):
            # No exception, no return value either.
            m.clone_vms()

    def test_required_clone_sanitizer_failure_is_not_retried(
        self, tmp_path: Path
    ):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        from boxman.exceptions import CloneSanitizerError
        from boxman.manager_parts.vms import _clone_with_retry

        provider = MagicMock()
        provider.clone_vm.side_effect = CloneSanitizerError(
            "virt-sysprep is not installed"
        )
        cluster = {"base_image": "tpl", "workdir": str(tmp_path)}

        with _patch("boxman.manager_parts.vms.time.sleep") as sleep:
            with pytest.raises(CloneSanitizerError, match="virt-sysprep"):
                _clone_with_retry(provider, cluster, {}, "vm01")

        provider.clone_vm.assert_called_once()
        sleep.assert_not_called()

    def test_auto_sanitizer_warning_survives_real_retry_wrapper(
        self, tmp_path: Path, captured_logs
    ):
        """The successful first attempt is suppressed, then its one safety
        notice is re-emitted outside that context instead of disappearing."""
        from unittest.mock import patch as _patch

        from boxman.manager_parts.vms import _clone_with_retry
        from boxman.providers.libvirt.session import LibVirtSession

        provider = LibVirtSession(config={
            "provider": {"libvirt": {"use_sudo": False}},
        })
        cluster = {"base_image": "tpl", "workdir": str(tmp_path)}

        with _patch(
            "boxman.providers.libvirt.clone_vm.VirtCloneCommand.execute",
            return_value=object(),
        ), _patch(
            "boxman.providers.libvirt.clone_vm.VirtSysprepCommand.execute",
            side_effect=OSError("virt-sysprep unavailable"),
        ):
            _clone_with_retry(provider, cluster, {}, "vm01")

        notices = [
            record.message for record in captured_logs.records
            if "clone_machine_id=auto" in record.message
        ]
        assert len(notices) == 1
        assert "virt-sysprep unavailable" in notices[0]

    def test_machine_id_override_warning_survives_real_retry_wrapper(
        self, tmp_path: Path, captured_logs
    ):
        """From Codex's review of #203: the clone_machine_id=off override
        warning was logged inside the retry wrapper's suppression, so a normal
        first-attempt success showed nothing."""
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        from boxman.manager_parts.vms import _clone_with_retry
        from boxman.providers.libvirt.session import LibVirtSession

        provider = LibVirtSession(config={
            "provider": {"libvirt": {"use_sudo": False}},
        })
        cluster = {"base_image": "tpl", "workdir": str(tmp_path)}

        with _patch(
            "boxman.providers.libvirt.clone_vm.VirtCloneCommand.execute",
            return_value=object(),
        ), _patch(
            "boxman.providers.libvirt.clone_vm.VirtSysprepCommand.execute",
            return_value=MagicMock(ok=True),
        ):
            _clone_with_retry(
                provider, cluster, {"clone_machine_id": "off"}, "vm01")

        warnings = [
            record.message for record in captured_logs.records
            if "cannot be honoured" in record.message
        ]
        assert len(warnings) == 1

    def test_failed_unsafe_clone_cleanup_is_not_retried(self, tmp_path: Path):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        from boxman.exceptions import CloneCleanupError
        from boxman.manager_parts.vms import _clone_with_retry

        provider = MagicMock()
        provider.clone_vm.side_effect = CloneCleanupError(
            "inspection failed; cleanup also failed; manual cleanup required"
        )
        cluster = {"base_image": "tpl", "workdir": str(tmp_path)}

        with _patch("boxman.manager_parts.vms.time.sleep") as sleep:
            with pytest.raises(CloneCleanupError, match="cleanup also failed"):
                _clone_with_retry(provider, cluster, {}, "vm01")

        provider.clone_vm.assert_called_once()
        sleep.assert_not_called()

    def test_provision_never_configures_or_starts_after_clone_failure(
        self, tmp_path: Path
    ):
        """A failed offline sanitizer exits through clone_vms before the
        configure/start phase, so the cloned guest can never boot with the
        inherited identity."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        m = self._mgr_with_one_vm(tmp_path)
        m.cache.projects = {}
        cli_args = SimpleNamespace(force=False, rebuild_templates=False)

        with _patch.object(m, '_update_sessions_with_runtime'), \
             _patch.object(m, '_find_existing_project_vms', return_value=[]), \
             _patch.object(m.cache, 'read_projects_cache'), \
             _patch.object(m, 'register_project_in_cache'), \
             _patch.object(m, '_expand_oci_base_images'), \
             _patch.object(m, 'ensure_templates_exist', return_value=True), \
             _patch.object(m, 'validate_base_images'), \
             _patch.object(m, 'provision_files'), \
             _patch.object(m, 'ensure_shared_bridges'), \
             _patch.object(m, 'define_networks'), \
             _patch.object(
                 m, 'clone_vms', side_effect=RuntimeError('sysprep failed')
             ), \
             _patch.object(
                 m, 'configure_and_start_vms', new=MagicMock()
             ) as configure_and_start:
            with pytest.raises(RuntimeError, match='sysprep failed'):
                m.provision(cli_args)

        configure_and_start.assert_not_called()


class TestCloneAndConfigureNewVmsExitCodeGuard:
    """
    Mirror of TestCloneVmsExitCodeGuard but for the `update` path
    (_clone_and_configure_new_vms). Same silent-failure bug if any
    clone worker fails — the configure/start steps would otherwise run
    against VMs that were never defined. The clone batch runs through
    ``_run_parallel`` (#85 item 4), which reports raised/killed workers
    as failures.
    """

    def _mgr_with_one_vm(self, tmp_path: Path):
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch
        with _patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'clusters': {
                'cluster_1': {
                    'workdir': str(tmp_path),
                    'base_image': 'tpl',
                    'vms': {'node01': {}},
                },
            },
        }
        m._provider = MagicMock()
        m._provider.provider_config = {}
        return m

    def test_raises_when_clone_subprocess_fails(self, tmp_path: Path):
        from unittest.mock import patch as _patch
        m = self._mgr_with_one_vm(tmp_path)
        new_vm_names = {'bprj__demo__bprj_cluster_1_node01'}
        failures = {
            'bprj__demo__bprj_cluster_1_node01': 'worker exited with code 1'}
        with _patch.object(m, '_ensure_libvirt_storage_pool'), \
             _patch.object(m, '_run_parallel', return_value=({}, failures)):
            with pytest.raises(ProvisionError, match="clone failed for 1 new VM"):
                m._clone_and_configure_new_vms(new_vm_names)

    def test_no_raise_when_all_clones_succeed(self, tmp_path: Path):
        """When clones succeed, control should move into the configure
        phase — _run_parallel is patched out, so no real workers run."""
        from unittest.mock import patch as _patch
        m = self._mgr_with_one_vm(tmp_path)
        new_vm_names = {'bprj__demo__bprj_cluster_1_node01'}
        with _patch.object(m, '_ensure_libvirt_storage_pool'), \
             _patch.object(m, '_run_parallel', return_value=({}, {})) as par:
            m._clone_and_configure_new_vms(new_vm_names)
        # clone batch + configure batch
        assert par.call_count == 2


class TestReconcileNetworksValidationFailures:
    """One invalid network block fails that network, not the whole run.

    ``plan_network`` rejects a block libvirt would refuse -- a bridge-mode
    network with no ``bridge.name``, say -- and reconcile has to report it
    against the network it came from and carry on: the sibling networks,
    and every VM, may be perfectly fine.
    """

    @staticmethod
    def _mgr_with_two_networks(tmp_path: Path):
        from unittest.mock import MagicMock
        with patch("boxman.manager.BoxmanCache"):
            m = BoxmanManager()
        m.config = {
            'project': 'demo',
            'clusters': {
                'cluster_1': {
                    'workdir': str(tmp_path),
                    'networks': {
                        'broken': {'mode': 'bridge'},
                        'healthy': {'mode': 'nat'},
                    },
                },
            },
        }
        m._provider = MagicMock()
        m._provider.provider_config = {}
        return m

    @pytest.mark.parametrize("error", [
        # schema rejection raised by the bridge-mode validator
        ConfigError("mode 'bridge' requires an existing Linux bridge name"),
        # the pre-existing dhcp-reservation rejection path
        ValueError("reservation is outside the network"),
    ])
    def test_a_bad_block_fails_alone_and_the_rest_still_plans(
        self, tmp_path: Path, error
    ):
        m = self._mgr_with_two_networks(tmp_path)

        def plan_network(name, info):
            if info.get('mode') == 'bridge':
                raise error
            return {'action': 'none'}

        m._provider.plan_network.side_effect = plan_network

        results = m.reconcile_networks()

        # only the broken network is recorded, and only as a failure
        assert list(results.values()) == ['failed']
        assert all('broken' in key for key in results)
        # the healthy sibling was still reached
        assert m._provider.plan_network.call_count == 2
