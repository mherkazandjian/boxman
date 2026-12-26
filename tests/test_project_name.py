"""
A project config that names no project.

The name of every VM, network and cache entry of a project starts with its
``project:``. A project config without one -- an empty file, ``[]``, ``{}``,
a mapping without the key, or ``project:`` with nothing after it -- ended
most verbs in ``KeyError: 'project'``, or had them name what they made for
``None`` (``bprj__None__bprj_c1_vm01``); ``conf``, ``ps``, ``ssh``, ``exec``
and ``run`` said "no project config found (conf.yml)", exit 1, whatever the
file was called.

Every verb that loads the project config now refuses it as it is loaded, in
one line naming the file, exit 2: before boxman.yml is read and before any
command. A verb that needs no project is not asked about one, and a conf.yml
that is not there is refused as before.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest
import yaml

from conftest import _run_cli
from test_cli_setup_order import SHAPE, WITHOUT_A_PROJECT, _every_sub_command

pytestmark = pytest.mark.unit


def libvirt(ws: str) -> dict:
    return {
        'project': 'named',
        'workspace': {'path': ws},
        'provider': {'libvirt': {'use_sudo': False}},
        'tasks': {'hello': {'command': 'echo hi', 'description': 'say hi'}},
        'clusters': {'c1': {
            'workdir': f'{ws}/c1', 'base_image': 'some-template',
            'admin_user': 'admin', 'admin_pass': 'secret',
            'networks': {'mgmt': {'mode': 'nat', 'ip': {
                'address': '10.77.0.1', 'netmask': '255.255.255.0',
                'dhcp': {'range': {'start': '10.77.0.10',
                                   'end': '10.77.0.100'}}}}},
            'vms': {'vm01': {
                'hostname': 'vm01', 'memory': 1024,
                'network_adapters': [{'name': 'adapter_1',
                                      'network_source': 'mgmt'}]}}}},
    }


def _without(ws: str) -> str:
    conf = libvirt(ws)
    del conf['project']
    return yaml.safe_dump(conf, sort_keys=False)


def _named(value):
    def text(ws: str) -> str:
        conf = libvirt(ws)
        conf['project'] = value
        return yaml.safe_dump(conf, sort_keys=False)
    return text


#: each way of naming no project, as the text of conf.yml
NAMES_NONE = {
    'an-empty-file': lambda ws: '',
    'an-empty-list': lambda ws: '[]\n',
    'an-empty-mapping': lambda ws: '{}\n',
    'no-project-key': _without,
    'project-with-nothing-after-it': _named(None),
    'project-an-empty-string': _named(''),
}

#: every sub-command that loads the project config, as typed
LOADS_ONE = [case for case in _every_sub_command()
             if SHAPE[case.handler] not in WITHOUT_A_PROJECT]


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setattr(time, 'sleep', lambda *_: None)
    monkeypatch.delenv('GATEWAYHOST', raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _app_config() -> Path:
    return Path(os.environ['HOME']) / '.config' / 'boxman' / 'boxman.yml'


def _refused(here, fake_shell, caplog) -> None:
    """Refused in one line naming the file, and nothing done: no command,
    no boxman.yml, no workspace."""
    assert _errors(caplog) == [
        f"{here / 'conf.yml'} names no project: add a line 'project: <name>'"]
    assert fake_shell.calls == []
    assert not _app_config().exists()
    assert not (here / 'ws').exists()


class TestAProjectConfigThatNamesNoProject:

    @pytest.mark.parametrize('case', LOADS_ONE, ids=[c.name for c in LOADS_ONE])
    def test_every_verb_that_loads_it_refuses_it(
            self, here, fake_shell, captured_logs, case):
        (here / 'conf.yml').write_text(_without(str(here / 'ws')))

        assert _run_cli(['--conf', str(here / 'conf.yml'), *case.argv]) == 2

        _refused(here, fake_shell, captured_logs)

    @pytest.mark.parametrize('verb', [['conf'], ['ps'], ['up'], ['destroy', '-y'],
                                      ['update'], ['snapshot', 'list'],
                                      ['create-templates'], ['run', 'hello']],
                             ids=lambda verb: ' '.join(verb))
    @pytest.mark.parametrize('how', list(NAMES_NONE))
    def test_whichever_way_it_names_none(
            self, here, fake_shell, captured_logs, how, verb):
        (here / 'conf.yml').write_text(NAMES_NONE[how](str(here / 'ws')))

        assert _run_cli(['--conf', str(here / 'conf.yml'), *verb]) == 2

        _refused(here, fake_shell, captured_logs)

    def test_ps_json_says_it_too(self, here, fake_shell, captured_logs):
        """`ps --json` silences the log around its work; the refusal is
        raised, and said once the work is over."""
        (here / 'conf.yml').write_text('{}\n')

        assert _run_cli(['--conf', str(here / 'conf.yml'), 'ps', '--json']) == 2

        _refused(here, fake_shell, captured_logs)


class TestWhatIsLeftAsItWas:

    def test_a_verb_that_needs_no_project_is_not_asked_about_one(
            self, here, fake_shell, captured_logs):
        (here / 'conf.yml').write_text('{}\n')

        assert _run_cli(['--conf', str(here / 'conf.yml'), 'list']) == 0

        assert _errors(captured_logs) == []

    @pytest.mark.parametrize('verb', [['conf'], ['up'], ['destroy', '-y']],
                             ids=lambda verb: ' '.join(verb))
    def test_no_conf_file_at_all_is_said_to_be_not_found(
            self, here, fake_shell, captured_logs, verb):
        assert _run_cli(['--conf', str(here / 'conf.yml'), *verb]) == 2

        assert _errors(captured_logs) == [
            f"project config not found: {here / 'conf.yml'}"]
        assert fake_shell.calls == []

    def test_storage_pools_with_no_conf_file_asks_this_hosts_libvirt(
            self, here, fake_shell, captured_logs):
        fake_shell.on(when=lambda call: True)

        assert _run_cli(['--conf', str(here / 'conf.yml'),
                         'storage', 'pools']) == 0

        assert _errors(captured_logs) == []

    @pytest.mark.parametrize('name', ["'0'", 'p'])
    def test_any_other_name_is_taken(self, here, fake_shell, captured_logs, name):
        """A name that is false is a name too: '0' in quotes, which written
        bare YAML takes for a number, and is refused at load
        (test_config_names)."""
        (here / 'conf.yml').write_text(
            yaml.safe_dump(libvirt(str(here / 'ws'))).replace(
                'project: named', f'project: {name}'))

        assert _run_cli(['--conf', str(here / 'conf.yml'), 'conf']) == 0

        assert _errors(captured_logs) == []
