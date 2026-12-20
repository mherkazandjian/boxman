"""
What a ``templates:`` entry of conf.yml gives the template builder.

``_create_templates_impl`` hands each entry's keys to ``CloudInitTemplate``.
These tests read the result off the builder it made, so they hold however
the keys are handed over: a key that is set arrives under its parameter, a
key that is set to nothing arrives as nothing, and a key that is absent
leaves the builder's own default.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from boxman.image_cache import ImageCache
from boxman.manager import BoxmanManager
from boxman.providers.libvirt.cloudinit import DEFAULT_DONE_MARKER

pytestmark = pytest.mark.unit

#: every attribute the builder takes from its arguments
ATTRIBUTES = (
    'template_name', 'image_path', 'cloudinit_userdata', 'cloudinit_metadata',
    'cloudinit_network_config', 'cloudinit_done_marker',
    'cloudinit_agent_timeout', 'cloudinit_guest_exec_timeout',
    'cloudinit_done_timeout', 'cloudinit_fallback_timeout', 'workdir',
    'provider_config', 'memory', 'vcpus', 'os_variant', 'disk_format',
    'disk_size', 'network', 'bridge', 'image_checksum',
)

#: conf key -> (builder attribute, a value that is not the default)
KEYS = {
    'cloudinit': ('cloudinit_userdata', "#cloud-config\nusers: []\n"),
    'cloudinit_metadata': ('cloudinit_metadata', "instance-id: i-1\n"),
    'cloudinit_network_config': ('cloudinit_network_config', "version: 2\n"),
    'cloudinit_done_marker': ('cloudinit_done_marker', "/var/lib/done"),
    'cloudinit_agent_timeout': ('cloudinit_agent_timeout', 301),
    'cloudinit_guest_exec_timeout': ('cloudinit_guest_exec_timeout', 121),
    'cloudinit_done_timeout': ('cloudinit_done_timeout', 122),
    'cloudinit_fallback_timeout': ('cloudinit_fallback_timeout', 181),
    'memory': ('memory', 4096),
    'vcpus': ('vcpus', 3),
    'os_variant': ('os_variant', "ubuntu24.04"),
    'disk_format': ('disk_format', "raw"),
    'disk_size': ('disk_size', "30G"),
    'network': ('network', "mgmt"),
    'bridge': ('bridge', "br7"),
}

#: what the builder holds when a template sets none of them
DEFAULTS = {
    'cloudinit_userdata': None, 'cloudinit_metadata': None,
    'cloudinit_network_config': None,
    # with the stock user-data, the builder knows its own marker
    'cloudinit_done_marker': DEFAULT_DONE_MARKER,
    'cloudinit_agent_timeout': 300, 'cloudinit_guest_exec_timeout': 120,
    'cloudinit_done_timeout': 120, 'cloudinit_fallback_timeout': 180,
    'memory': 2048, 'vcpus': 2, 'os_variant': 'generic',
    'disk_format': 'qcow2', 'disk_size': None, 'network': 'default',
    'bridge': None,
}

PROVIDER = {'uri': 'qemu:///system', 'use_sudo': False}


def _build(templates: dict) -> tuple[list[str], dict[str, dict], MagicMock, MagicMock]:
    """Run ``_create_templates_impl`` over *templates* and return what it
    reported as failed, each builder's attributes by template name, the
    logger, and the directory-preparing stub."""
    with patch("boxman.manager.BoxmanCache"):
        m = BoxmanManager()
    m.config = {'project': 'demo', 'provider': {'libvirt': dict(PROVIDER)},
                'templates': templates}
    m.app_config = {'cache': {'enabled': False}}
    m.logger = MagicMock()
    virsh = MagicMock()
    virsh.execute.return_value = MagicMock(ok=True, stdout="")
    built: dict[str, dict] = {}

    def create_template(template, force=False):
        built[template.template_name] = {
            **{name: getattr(template, name) for name in ATTRIBUTES},
            'image_cache': template.image_cache,
        }
        return True

    with patch("boxman.providers.libvirt.session.VirshCommand", return_value=virsh), \
         patch.object(m, "_ensure_writable_dir") as ensure_dir, \
         patch("boxman.providers.libvirt.cloudinit.CloudInitTemplate."
               "create_template", create_template):
        failed = m._create_templates_impl()
    return failed, built, m.logger, ensure_dir


class TestWhatATemplateEntryGivesItsBuilder:

    def test_an_entry_with_only_an_image_leaves_every_default(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        failed, built, _log, _dirs = _build({'tpl': {'image': image,
                                                     'workdir': workdir}})
        assert failed == []
        got = built['tpl']
        assert isinstance(got.pop('image_cache'), ImageCache)
        assert got == {
            'template_name': 'tpl', 'image_path': image, 'workdir': workdir,
            'provider_config': {**PROVIDER, 'runtime': 'local'},
            'image_checksum': None, **DEFAULTS}

    def test_every_key_that_is_set_reaches_its_parameter(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        entry = {'name': 'the-vm', 'workdir': workdir,
                 'image': {'uri': image, 'checksum': 'sha256:abc'},
                 **{key: value for key, (_attr, value) in KEYS.items()}}
        failed, built, _log, _dirs = _build({'tpl': entry})
        assert failed == []
        got = built['the-vm']
        got.pop('image_cache')
        assert got == {
            'template_name': 'the-vm', 'image_path': image, 'workdir': workdir,
            'provider_config': {**PROVIDER, 'runtime': 'local'},
            'image_checksum': 'sha256:abc',
            **{attr: value for attr, value in KEYS.values()}}

    @pytest.mark.parametrize("key", sorted(KEYS))
    def test_one_key_alone_changes_only_its_own_parameter(self, tmp_path: Path, key):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        attr, value = KEYS[key]
        _failed, built, _log, _dirs = _build({
            'tpl': {'image': image, 'workdir': workdir, key: value}})
        expected = dict(DEFAULTS)
        expected[attr] = value
        if key in ('cloudinit', 'cloudinit_done_marker'):
            # with user-data of its own, a template has no marker unless it
            # names one
            expected['cloudinit_done_marker'] = (
                value if key == 'cloudinit_done_marker' else None)
        assert {a: built['tpl'][a] for a in DEFAULTS} == expected

    @pytest.mark.parametrize("key", sorted(
        k for k in KEYS if not k.endswith('_timeout')))
    def test_a_key_set_to_nothing_arrives_as_nothing(self, tmp_path: Path, key):
        """``memory:`` with no value is not the same as no ``memory:``."""
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        attr, _value = KEYS[key]
        _failed, built, _log, _dirs = _build({
            'tpl': {'image': image, 'workdir': workdir, key: None}})
        expected = dict(DEFAULTS)
        expected[attr] = None
        if key in ('cloudinit', 'cloudinit_done_marker'):
            expected['cloudinit_done_marker'] = DEFAULT_DONE_MARKER
        assert {a: built['tpl'][a] for a in DEFAULTS} == expected

    @pytest.mark.parametrize("key", sorted(
        k for k in KEYS if k.endswith('_timeout')))
    def test_a_timeout_set_to_nothing_fails_that_template(self, tmp_path: Path, key):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        failed, built, log, _dirs = _build({
            'tpl': {'image': image, 'workdir': workdir, key: None}})
        assert failed == ['tpl']
        assert built == {}
        errors = [c.args[0] for c in log.error.call_args_list]
        assert errors[0].startswith(f"template 'tpl': {key}")
        assert errors[-1] == "failed to create template 'tpl'"

    def test_a_key_the_builder_does_not_know_is_not_passed(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        failed, built, _log, _dirs = _build({
            'tpl': {'image': image, 'workdir': workdir,
                    'comment': 'x', 'image_cache': 'no', 'provider_config': {},
                    'template_name': 'no', 'image_path': '/no',
                    'image_checksum': 'no'}})
        assert failed == []
        got = built['tpl']
        assert isinstance(got['image_cache'], ImageCache)
        assert got['image_path'] == image
        assert got['image_checksum'] is None
        assert got['provider_config'] == {**PROVIDER, 'runtime': 'local'}


class TestTheKeysWithRulesOfTheirOwn:
    """``name``, ``image`` and ``workdir`` are not handed over as they are."""

    def test_the_name_defaults_to_the_entrys_key(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        _failed, built, log, dirs = _build({
            'a': {'image': image, 'workdir': workdir},
            'b': {'image': image, 'workdir': workdir, 'name': 'named'}})
        assert sorted(built) == ['a', 'named']
        assert [c.args[0] for c in dirs.call_args_list] == [
            workdir, os.path.join(workdir, 'a'),
            workdir, os.path.join(workdir, 'named')]
        infos = [c.args[0] for c in log.info.call_args_list]
        assert "creating template 'a' -> VM name 'a'" in infos
        assert "creating template 'b' -> VM name 'named'" in infos

    def test_an_image_mapping_gives_the_uri_and_the_checksum(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        _failed, built, _log, _dirs = _build({
            'with': {'image': {'uri': image, 'checksum': 'md5:1'}, 'workdir': workdir},
            'without': {'image': {'uri': image}, 'workdir': workdir}})
        assert (built['with']['image_path'], built['with']['image_checksum']) \
            == (image, 'md5:1')
        assert (built['without']['image_path'], built['without']['image_checksum']) \
            == (image, None)

    def test_file_is_taken_for_image_with_a_warning(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        _failed, built, log, _dirs = _build({
            'tpl': {'file': image, 'workdir': workdir}})
        assert built['tpl']['image_path'] == image
        log.warning.assert_called_once_with(
            "template 'tpl': 'file' is not a valid key, "
            f"did you mean 'image'? Using '{image}' as the image path.")

    def test_image_wins_over_file(self, tmp_path: Path):
        image, workdir = str(tmp_path / 'base.qcow2'), str(tmp_path / 't')
        _failed, built, log, _dirs = _build({
            'tpl': {'image': image, 'file': '/other.qcow2', 'workdir': workdir}})
        assert built['tpl']['image_path'] == image
        log.warning.assert_not_called()

    def test_without_a_workdir_templates_go_to_the_shared_default(self, tmp_path: Path):
        image = str(tmp_path / 'base.qcow2')
        default = os.path.expanduser('~/boxman-templates')
        _failed, built, _log, dirs = _build({'tpl': {'image': image}})
        assert built['tpl']['workdir'] == default
        assert [c.args[0] for c in dirs.call_args_list] == [
            default, os.path.join(default, 'tpl')]

    def test_a_workdir_is_handed_over_with_its_tilde_expanded(self, tmp_path: Path):
        image = str(tmp_path / 'base.qcow2')
        _failed, built, _log, dirs = _build({
            'tpl': {'image': image, 'workdir': '~/elsewhere'}})
        expanded = os.path.expanduser('~/elsewhere')
        assert built['tpl']['workdir'] == expanded
        assert dirs.call_args_list[0].args[0] == expanded
