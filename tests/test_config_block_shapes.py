"""
A config block boxman reads as a mapping, written as something else.

Each block below is read with ``.items()``, ``.get()``, ``in`` or a
subscript by some verb. Written as a list (``vms: [vm01]``), a string or a
number, it ended in an ``AttributeError`` or ``TypeError`` traceback: on
every verb for the project file itself, ``clusters``, a cluster, its
``vms`` / ``boxes`` and ``files``, a VM, ``workspace``, ``workspace.files``
and ``provider``; on most for a provider's block; on ``up`` and ``update``
for ``templates``, ``shared_networks``, a cluster's ``networks`` and their
entries; on ``run`` for ``tasks``. A VM's ``cpus`` and ``memballoon``, a
docker-compose box and ``compose_extra`` failed once the VM or the cluster
was being made.

The load now refuses each in one line naming it by its path and saying what
it is, exit 2, before anything runs, whatever the verb. A block there with
nothing under it, or written ``[]``, is the empty block (as #355 made
``vms:`` with nothing under it); a named entry with nothing under it (a
cluster, a VM or box, a template, a shared network, a task) is refused.
"""

from __future__ import annotations

import copy
import datetime
import logging
import os
import re
import shutil
import time
from pathlib import Path

import pytest
import yaml

from boxman.manager import BoxmanManager
from conftest import _run_cli, make_bare_manager

pytestmark = pytest.mark.unit

#: what the line says after the path of a block written as a list
A_LIST = ("is a list; it must be a mapping: write what is under it as "
          "'name: ...' lines, with no '- ' before them")


def libvirt(ws: str) -> dict:
    return {
        'project': 'shapes',
        'workspace': {'path': ws, 'files': {'notes.txt': 'hi\n'}},
        'provider': {'libvirt': {'use_sudo': False}},
        'templates': {'t1': {'name': 'unused-template',
                             'image': {'uri': 'file:///nonexistent.qcow2'}}},
        'shared_networks': {'sn1': {'bridge': 'brsn1'}},
        'tasks': {'hello': {'command': 'echo hi', 'description': 'say hi'}},
        'clusters': {'c1': {
            'workdir': f'{ws}/c1', 'base_image': 'some-template',
            'admin_user': 'admin', 'admin_pass': 'secret',
            'files': {'extra.txt': 'x\n'},
            'networks': {'mgmt': {'mode': 'nat', 'ip': {
                'address': '10.77.0.1', 'netmask': '255.255.255.0',
                'dhcp': {'range': {'start': '10.77.0.10',
                                   'end': '10.77.0.100'}}}}},
            'vms': {'vm01': {
                'hostname': 'vm01', 'memory': 1024,
                'cpus': {'sockets': 1, 'cores': 1, 'threads': 1},
                'memballoon': {'autodeflate': True},
                'network_adapters': [{'name': 'adapter_1',
                                      'network_source': 'mgmt'}]}}}},
    }


def libvirt_v2(ws: str) -> dict:
    """The same project under ``version: '2.0'``: its VMs under ``boxes:``."""
    conf = libvirt(ws)
    conf['version'] = '2.0'
    conf['clusters']['c1']['boxes'] = conf['clusters']['c1'].pop('vms')
    return conf


def compose(ws: str) -> dict:
    return {
        'version': '2.0', 'project': 'shapes',
        'workspace': {'path': ws},
        'provider': {'docker-compose': {'project_name': 'shapes'}},
        'clusters': {'web': {
            'provider': 'docker-compose', 'workdir': f'{ws}/web',
            'compose_extra': {'x-note': 'n'},
            'boxes': {'app': {'image': 'nginx:1',
                              'compose_extra': {'labels': {'a': 'b'}}}}}},
    }


KINDS = {'libvirt': libvirt, 'v2': libvirt_v2, 'compose': compose}

#: every block the load checks, by the project it is in and its path
BLOCKS = [
    ('libvirt', 'workspace'), ('libvirt', 'workspace.files'),
    ('libvirt', 'provider'), ('libvirt', 'provider.libvirt'),
    ('compose', 'provider.docker-compose'),
    ('libvirt', 'templates'), ('libvirt', 'templates.t1'),
    ('libvirt', 'shared_networks'), ('libvirt', 'shared_networks.sn1'),
    ('libvirt', 'tasks'), ('libvirt', 'tasks.hello'),
    ('libvirt', 'hooks'), ('libvirt', 'containerlab'),
    ('libvirt', 'clusters'), ('libvirt', 'clusters.c1'),
    ('libvirt', 'clusters.c1.networks'), ('libvirt', 'clusters.c1.files'),
    ('libvirt', 'clusters.c1.vms'), ('libvirt', 'clusters.c1.vms.vm01'),
    ('libvirt', 'clusters.c1.vms.vm01.cpus'),
    ('libvirt', 'clusters.c1.vms.vm01.memballoon'),
    ('v2', 'clusters.c1.boxes'), ('v2', 'clusters.c1.boxes.vm01'),
    ('v2', 'clusters.c1.boxes.vm01.cpus'),
    ('compose', 'clusters.web'), ('compose', 'clusters.web.compose_extra'),
    ('compose', 'clusters.web.boxes'), ('compose', 'clusters.web.boxes.app'),
    ('compose', 'clusters.web.boxes.app.compose_extra'),
]
#: the named entries: one with nothing under it is refused too
ENTRIES = {'templates.t1', 'shared_networks.sn1', 'tasks.hello', 'clusters.c1',
           'clusters.c1.vms.vm01', 'clusters.c1.boxes.vm01', 'clusters.web',
           'clusters.web.boxes.app'}
#: what a block there with nothing under it is, once loaded: the empty
#: mapping, nothing, or no block at all
EMPTY_IS = {'workspace': 'absent', 'clusters.c1.vms.vm01.cpus': None,
            'clusters.c1.vms.vm01.memballoon': None,
            'clusters.c1.boxes.vm01.cpus': None,
            'clusters.web.compose_extra': None,
            'clusters.web.boxes.app.compose_extra': None}
EMPTIES = [(kind, path) for kind, path in BLOCKS if path not in ENTRIES]

VERBS = [['conf'], ['ps'], ['up'], ['destroy', '-y']]


def _ids(blocks):
    return [path if kind != 'v2' else f'v2:{path}' for kind, path in blocks]


def _put(conf: dict, path: str, value) -> None:
    *parents, key = path.split('.')
    for name in parents:
        conf = conf[name]
    conf[key] = copy.deepcopy(value)


def _write(where: Path, kind: str, path: str, value) -> str:
    """The project of *kind*, with *value* at *path*, as ``conf.yml`` in
    *where*; its workspace under *where* too."""
    where.mkdir(parents=True, exist_ok=True)
    conf = KINDS[kind](str(where / 'ws'))
    _put(conf, path, value)
    (where / 'conf.yml').write_text(yaml.safe_dump(conf, sort_keys=False))
    return str(where / 'conf.yml')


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


class TestABlockThatIsNoMapping:

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('kind, path', BLOCKS, ids=_ids(BLOCKS))
    def test_a_list_is_refused_in_one_line_before_anything_runs(
            self, here, fake_shell, captured_logs, kind, path, verb):
        conf = _write(here, kind, path, ['x'])

        assert _run_cli(['--conf', conf, *verb]) == 2

        assert _errors(captured_logs) == [f"{path} {A_LIST}"]
        assert fake_shell.calls == []
        # refused at load: before boxman.yml is read (or made), and nothing
        # of the workspace is there
        assert not _app_config().exists()
        assert not (here / 'ws').exists()

    @pytest.mark.parametrize('kind, path, value, what', [
        ('libvirt', 'clusters.c1.vms', 'vm01', "a string ('vm01')"),
        ('libvirt', 'clusters.c1.vms.vm01', 'ubuntu', "a string ('ubuntu')"),
        ('libvirt', 'clusters.c1.vms.vm01.cpus', 4, "a number (4)"),
        ('libvirt', 'clusters.c1.vms.vm01.memballoon', True,
         "a boolean (true)"),
        ('libvirt', 'workspace.files', 'x' * 50, f"a string ('{'x' * 37}...')"),
        ('libvirt', 'clusters', 2.5, "a number (2.5)"),
        ('compose', 'clusters.web.boxes.app.compose_extra', 'labels',
         "a string ('labels')"),
    ], ids=lambda value: str(value)[:20])
    def test_a_string_or_a_number_is_said_to_be_one(
            self, here, fake_shell, captured_logs, kind, path, value, what):
        conf = _write(here, kind, path, value)

        assert _run_cli(['--conf', conf, 'ps']) == 2

        assert _errors(captured_logs) == [f"{path} is {what}; it must be a mapping"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('empty', [None, []], ids=['nothing', 'empty-list'])
    @pytest.mark.parametrize('kind, path', [
        (kind, path) for kind, path in BLOCKS if path in ENTRIES],
        ids=_ids([(kind, path) for kind, path in BLOCKS if path in ENTRIES]))
    def test_an_entry_with_nothing_under_it_is_refused(
            self, here, fake_shell, captured_logs, kind, path, empty):
        conf = _write(here, kind, path, empty)

        assert _run_cli(['--conf', conf, 'up']) == 2

        assert _errors(captured_logs) == [f"{path} is empty; it must be a mapping"]
        assert fake_shell.calls == []


class TestTheProjectFile:

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('text, what', [
        ('- project: p\n  clusters: {}\n', A_LIST),
        ('hello\n', "is a string ('hello'); it must be a mapping"),
        ('3\n', "is a number (3); it must be a mapping"),
    ], ids=['list', 'string', 'number'])
    def test_one_that_is_no_mapping_is_refused(
            self, here, fake_shell, captured_logs, text, what, verb):
        (here / 'conf.yml').write_text(text)

        assert _run_cli(['--conf', str(here / 'conf.yml'), *verb]) == 2

        assert _errors(captured_logs) == [f"{here / 'conf.yml'} {what}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('verb', [['conf'], ['ps']])
    @pytest.mark.parametrize('text', ['', '[]\n', '{}\n'],
                             ids=['empty-file', 'empty-list', 'empty-mapping'])
    def test_an_empty_one_is_no_project(self, here, fake_shell, captured_logs,
                                        text, verb):
        (here / 'conf.yml').write_text(text)

        assert _run_cli(['--conf', str(here / 'conf.yml'), *verb]) == 2

        assert _errors(captured_logs) == [
            f"{here / 'conf.yml'} names no project: add a line 'project: <name>'"]
        assert fake_shell.calls == []


class TestAnEmptyListIsTheEmptyBlock:

    @pytest.mark.parametrize('kind, path', EMPTIES, ids=_ids(EMPTIES))
    def test_it_loads_as_the_block_with_nothing_under_it(self, here, kind, path):
        def load(value, where):
            return make_bare_manager().load_config(
                _write(here / where, kind, path, value))

        empty_list, nothing = load([], 'a'), load(None, 'b')

        # a libvirt cluster's boxes: are its vms: once loaded
        loaded = path.replace('c1.boxes', 'c1.vms') if kind == 'v2' else path
        *parents, key = loaded.split('.')
        for name in parents:
            empty_list, nothing = empty_list[name], nothing[name]
        expected = EMPTY_IS.get(path, {})
        if expected == 'absent':
            assert key not in empty_list and key not in nothing
        else:
            assert empty_list[key] == nothing[key] == expected

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('kind, path', EMPTIES, ids=_ids(EMPTIES))
    def test_every_verb_does_what_it_does_with_nothing_under_it(
            self, here, monkeypatch, fake_shell, captured_logs, kind, path,
            verb):
        """The same exit, error lines and commands, each run in a folder,
        a ``HOME`` and a projects cache of its own."""
        fake_shell.on(when=lambda call: True)

        def run(value, where):
            home = here / f'home-{where}'
            home.mkdir()
            monkeypatch.setenv('HOME', str(home))
            monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
            monkeypatch.setattr('boxman.config_cache.DEFAULT_CACHE_DIR',
                                str(here / f'cache-{where}'))
            conf = _write(here / where, kind, path, value)
            first_call, first_record = len(fake_shell.calls), len(captured_logs.records)
            code = _run_cli(['--conf', conf, *verb])
            same = re.compile(re.escape(str(here)) + r'/(home-)?' + where
                              # a compose file is checked under a name of its own
                              + r'|\.[0-9a-f]{8}\.candidate')
            return (code,
                    [same.sub('<here>', r.getMessage())
                     for r in captured_logs.records[first_record:]
                     if r.levelno >= logging.ERROR],
                    [same.sub('<here>', call.command)
                     for call in fake_shell.calls[first_call:]])

        assert run([], 'a') == run(None, 'b')


class TestWhatTheLoadLeavesAlone:
    """Shapes the load must not refuse: each is read as what it is, or not
    read at all."""

    @pytest.mark.parametrize('kind, path, value', [
        # beside a provider's block, as data/templates/conf.libvirt.yml has
        ('libvirt', 'provider.verbose', True),
        # a compose box drops a key it does not know, with a warning
        ('compose', 'clusters.web.boxes.app.cpus', 0.5),
        # a mapping, or true
        ('libvirt', 'clusters.c1.vms.vm01.unattend', True),
        # a mapping, or the image's uri
        ('libvirt', 'templates.t1.image', 'file:///nonexistent.qcow2'),
        # a compose box's build: a context, or a mapping
        ('compose', 'clusters.web.boxes.app.build', '.'),
        # version 1.0 reads no boxes:, it only warns of them
        ('libvirt', 'clusters.c1.boxes', ['web']),
    ], ids=lambda value: str(value))
    def test_it_loads(self, here, kind, path, value):
        conf = BoxmanManager(config=_write(here, kind, path, value)).config

        *parents, key = path.split('.')
        for name in parents:
            conf = conf[name]
        assert conf[key] == value


# ---------------------------------------------------------------------------
# boxman.yml
# ---------------------------------------------------------------------------

def app_config(here: Path) -> dict:
    return {
        'runtime': 'local',
        'runtime_config': {'runtime_container': 'boxman-libvirt-default'},
        'ssh': {'authorized_keys': []},
        'cache': {'enabled': True, 'cache_dir': str(here / 'cache')},
        'providers': {'libvirt': {'use_sudo': False},
                      'virtualbox': {'use_sudo': False}},
    }


#: every block of boxman.yml read as a mapping
APP_BLOCKS = ['providers', 'providers.libvirt', 'providers.virtualbox', 'ssh',
              'cache', 'runtime_config']


def _write_app(where: Path, path: str, value) -> Path:
    """boxman.yml in *where*, with *value* at *path*; *value* is the whole
    file when *path* is empty, and nothing at all when it is None."""
    where.mkdir(parents=True, exist_ok=True)
    if path:
        config = app_config(where)
        _put(config, path, value)
    else:
        config = value
    app = where / 'boxman.yml'
    app.write_text('' if config is None else yaml.safe_dump(config, sort_keys=False))
    return app


class TestTheBlocksOfBoxmanYml:
    """boxman.yml's blocks, read as mappings, as the project config's are:
    ``providers`` (left empty it was oddity 10, a traceback on every verb
    that builds a session) and each provider's block, ``ssh``, ``cache``,
    ``runtime_config``, and the file itself."""

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('path', APP_BLOCKS)
    def test_a_list_is_refused_naming_the_file_and_the_block(
            self, here, fake_shell, captured_logs, path, verb):
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, path, ['x'])

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb]) == 2

        assert _errors(captured_logs) == [f"{path} in {app} {A_LIST}"]
        assert fake_shell.calls == []
        assert not (here / 'ws').exists()

    @pytest.mark.parametrize('path, value, what', [
        ('providers', 'libvirt', "a string ('libvirt')"),
        ('providers.libvirt', 3, "a number (3)"),
        ('ssh', True, "a boolean (true)"),
        ('cache', '~/.cache', "a string ('~/.cache')"),
    ], ids=lambda value: str(value))
    def test_a_string_or_a_number_is_said_to_be_one(
            self, here, fake_shell, captured_logs, path, value, what):
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, path, value)

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), 'up']) == 2

        assert _errors(captured_logs) == [
            f"{path} in {app} is {what}; it must be a mapping"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('value, what', [
        (['runtime: local'], A_LIST),
        ('local', "is a string ('local'); it must be a mapping"),
        (2, "is a number (2); it must be a mapping"),
    ], ids=['list', 'string', 'number'])
    def test_the_file_itself_is_refused_when_it_is_no_mapping(
            self, here, fake_shell, captured_logs, value, what, verb):
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, '', value)

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb]) == 2

        assert _errors(captured_logs) == [f"{app} {what}"]
        assert fake_shell.calls == []

    def test_a_verb_that_does_not_read_it_is_not_refused(
            self, here, fake_shell, captured_logs):
        """`run` needs the project and no more: boxman.yml is not read."""
        fake_shell.on(when=lambda call: True)
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, 'providers', ['x'])

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app),
                         'run', '--cmd', 'true']) == 0

        assert _errors(captured_logs) == []


class TestAnEmptyBlockOfBoxmanYml:

    @pytest.mark.parametrize('path', ['', *APP_BLOCKS], ids=['file', *APP_BLOCKS])
    @pytest.mark.parametrize('empty', [None, []], ids=['nothing', 'empty-list'])
    def test_it_loads_as_the_empty_mapping(self, here, path, empty):
        from boxman.scripts.app import load_boxman_config

        loaded = load_boxman_config(str(_write_app(here, path, empty)))

        if not path:
            assert loaded == {}
            return
        *parents, key = path.split('.')
        for name in parents:
            loaded = loaded[name]
        assert loaded[key] == {}

    @pytest.mark.parametrize('verb', [['conf'], ['up'], ['-vvv', 'up'],
                                      ['import-image', '--uri',
                                       'file:///nowhere/manifest.json',
                                       '--provider', 'libvirt']],
                             ids=lambda verb: ' '.join(verb))
    @pytest.mark.parametrize('path', ['', *APP_BLOCKS], ids=['file', *APP_BLOCKS])
    def test_every_verb_does_what_it_does_with_the_empty_mapping(
            self, here, monkeypatch, fake_shell, captured_logs, path, verb):
        """``[]`` and nothing under it go as ``{}`` does: the same exit,
        error lines and commands, each run in a folder, a ``HOME`` and a
        projects cache of its own."""
        fake_shell.on(when=lambda call: True)

        def run(value, where):
            home = here / f'home-{where}'
            home.mkdir()
            monkeypatch.setenv('HOME', str(home))
            monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
            monkeypatch.setattr('boxman.config_cache.DEFAULT_CACHE_DIR',
                                str(here / f'cache-{where}'))
            conf = _write(here / where, 'libvirt', 'project', 'shapes')
            app = _write_app(here / where, path, value)
            first_call, first_record = len(fake_shell.calls), len(captured_logs.records)
            code = _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb])
            same = re.compile(re.escape(str(here)) + r'/(home-)?' + where)
            return (code,
                    [same.sub('<here>', r.getMessage())
                     for r in captured_logs.records[first_record:]
                     if r.levelno >= logging.ERROR],
                    [same.sub('<here>', call.command)
                     for call in fake_shell.calls[first_call:]])

        assert run([], 'a') == run(None, 'b') == run({}, 'c')


#: boxman.yml's global ssh keys, by their path
KEYS = 'ssh.authorized_keys'
A_KEY = ('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9o'
         'kWi0dh2l9GKJl you@host')
#: what is said after the path of one that is no list
NO_LIST = "it must be a list: write each key on a line of its own, with '- ' before it"
#: what an entry of it is
AN_ENTRY_IS = "a string: a public key, 'file://<path>' or '${env:VAR}'"


def _keys_read_from(app: Path, out: Path) -> tuple[list, str | None]:
    """The keys of the boxman.yml *app* as the global key reader takes
    them, and what the key writer writes of them to *out* (None for no
    file)."""
    from boxman.scripts.app import load_boxman_config

    manager = BoxmanManager()
    manager.load_app_config(load_boxman_config(str(app)))
    keys = manager.get_global_authorized_keys()
    manager.write_global_authorized_keys_file(str(out))
    return keys, (out.read_text() if out.exists() else None)


class TestTheGlobalSshKeys:
    """boxman.yml's ``ssh.authorized_keys``: a list, each entry a public
    key, ``file://<path>`` or ``${env:VAR}``. The reader iterated what it
    was given: one key written as a string was read a character at a time,
    and each character written to the guests as a key; a mapping by its
    keys. Nothing under it, a number, or an entry that is no string ended
    the key writer in a ``TypeError`` traceback, once the VMs were made."""

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('value, what', [
        (A_KEY, f"a string ({A_KEY[:37] + '...'!r})"),
        ('file://~/.ssh/id_ed25519.pub',
         "a string ('file://~/.ssh/id_ed25519.pub')"),
        ({'key': A_KEY}, 'a mapping'),
        (3, 'a number (3)'),
        (True, 'a boolean (true)'),
    ], ids=['a-key', 'a-file', 'mapping', 'number', 'boolean'])
    def test_one_that_is_no_list_is_refused_before_anything_runs(
            self, here, fake_shell, captured_logs, value, what, verb):
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, KEYS, value)

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb]) == 2

        assert _errors(captured_logs) == [f"{KEYS} in {app} is {what}; {NO_LIST}"]
        assert fake_shell.calls == []
        assert not (here / 'ws').exists()

    @pytest.mark.parametrize('verb', [['conf'], ['up']], ids=' '.join)
    @pytest.mark.parametrize('entry, what', [
        (42, 'a number (42)'), ({'key': A_KEY}, 'a mapping'),
        ([A_KEY], 'a list'), (True, 'a boolean (true)'),
    ], ids=['number', 'mapping', 'list', 'boolean'])
    def test_an_entry_that_is_no_string_is_refused_naming_it(
            self, here, fake_shell, captured_logs, entry, what, verb):
        conf = _write(here, 'libvirt', 'project', 'shapes')
        app = _write_app(here, KEYS, [A_KEY, entry])

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb]) == 2

        assert _errors(captured_logs) == [
            f"{KEYS}[1] in {app} is {what}; it must be {AN_ENTRY_IS}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('value', [None, [], {}, [None], [None, None]],
                             ids=['nothing', 'empty-list', 'empty-mapping',
                                  'an-empty-entry', 'two-empty-entries'])
    def test_with_no_key_in_it_it_is_the_empty_list(self, here, value):
        """An entry with nothing after its ``- `` is no key: the shipped
        boxman.yml's ``{{ env("BOXMAN_SSH_PUBKEY") }}`` with it unset."""
        keys, written = _keys_read_from(_write_app(here, KEYS, value),
                                        here / 'out' / 'keys')

        assert (keys, written) == ([], None)

    def test_an_empty_entry_beside_a_key_is_left_out(self, here):
        keys, written = _keys_read_from(_write_app(here, KEYS, [None, A_KEY]),
                                        here / 'out' / 'keys')

        assert (keys, written) == ([A_KEY], f'{A_KEY}\n')

    def test_its_three_entry_formats_are_read_as_before(
            self, here, monkeypatch, fake_shell, captured_logs):
        monkeypatch.setenv('BOXMAN_TEST_PUBKEY', 'ssh-ed25519 CCCC env@host')
        (here / 'k.pub').write_text('ssh-rsa BBBB file@host\n')
        app = _write_app(here, KEYS, [A_KEY, f'file://{here}/k.pub',
                                      '${env:BOXMAN_TEST_PUBKEY}'])
        conf = _write(here, 'libvirt', 'project', 'shapes')

        assert _run_cli(['--conf', conf, '--boxman-conf', str(app), 'conf']) == 0

        keys = [A_KEY, 'ssh-rsa BBBB file@host', 'ssh-ed25519 CCCC env@host']
        assert _keys_read_from(app, here / 'out' / 'keys') == (
            keys, ''.join(f'{key}\n' for key in keys))
        assert _errors(captured_logs) == []

    @pytest.mark.parametrize('verb', [['conf'], ['up']], ids=' '.join)
    def test_every_verb_does_with_nothing_under_it_what_it_does_with_none(
            self, here, monkeypatch, fake_shell, captured_logs, verb):
        """``[]``, nothing under it, ``{}`` and an empty entry go as no
        key does: the same exit, error lines and commands, each run in a
        folder, a ``HOME`` and a projects cache of its own."""
        fake_shell.on(when=lambda call: True)

        def run(value, where):
            home = here / f'home-{where}'
            home.mkdir()
            monkeypatch.setenv('HOME', str(home))
            monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
            monkeypatch.setattr('boxman.config_cache.DEFAULT_CACHE_DIR',
                                str(here / f'cache-{where}'))
            conf = _write(here / where, 'libvirt', 'project', 'shapes')
            app = _write_app(here / where, KEYS, value)
            first_call, first_record = len(fake_shell.calls), len(captured_logs.records)
            code = _run_cli(['--conf', conf, '--boxman-conf', str(app), *verb])
            same = re.compile(re.escape(str(here)) + r'/(home-)?' + where)
            return (code,
                    [same.sub('<here>', r.getMessage())
                     for r in captured_logs.records[first_record:]
                     if r.levelno >= logging.ERROR],
                    [same.sub('<here>', call.command)
                     for call in fake_shell.calls[first_call:]])

        assert run([], 'a') == run(None, 'b') == run({}, 'c') == run([None], 'd')


# ---------------------------------------------------------------------------
# Inside other schemas: a compose box's build:, a lab's topology
# ---------------------------------------------------------------------------

#: what a docker-compose box's build: is
BUILD_IS = "a string (the build context) or a mapping"
#: a compose box's build: written as what the generator cannot take
#: (dict() of it fails): the error of dict() ended the cluster's bring-up
BUILDS_REFUSED = [
    (['.'], A_LIST.replace('a mapping', BUILD_IS)),
    ([{'context': '.'}, {'dockerfile': 'Containerfile'}],
     A_LIST.replace('a mapping', BUILD_IS)),
    (3, f"is a number (3); it must be {BUILD_IS}"),
    (True, f"is a boolean (true); it must be {BUILD_IS}"),
    (None, f"is empty; it must be {BUILD_IS}"),
]


class TestAComposeBoxsBuild:

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('value, what', BUILDS_REFUSED,
                             ids=['list', 'list-of-mappings', 'number', 'boolean',
                                  'nothing'])
    def test_one_the_generator_cannot_take_is_refused_at_load(
            self, here, fake_shell, captured_logs, value, what, verb):
        conf = _write(here, 'compose', 'clusters.web.boxes.app.build', value)

        assert _run_cli(['--conf', conf, *verb]) == 2

        assert _errors(captured_logs) == [
            f"clusters.web.boxes.app.build {what}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('value, built', [
        ('./app', 'app'),
        ('https://github.com/x/y.git#main', 'https://github.com/x/y.git#main'),
        ({'context': './app', 'dockerfile': 'Containerfile'},
         {'context': 'app', 'dockerfile': 'Containerfile'}),
        ({}, {'context': '.'}),
        ([], {'context': '.'}),
        ([['context', './app']], {'context': 'app'}),
    ], ids=['context', 'remote-context', 'mapping', 'empty-mapping',
            'empty-list', 'pairs'])
    def test_every_form_it_takes_is_built_as_before(
            self, here, fake_shell, captured_logs, value, built):
        """A string is the context (a local one made absolute against the
        conf.yml's folder); a mapping, or what ``dict()`` makes one of, is
        compose's long form."""
        fake_shell.on(when=lambda call: True)
        conf = _write(here, 'compose', 'clusters.web.boxes.app.build', value)

        assert _run_cli(['--conf', conf, 'up']) == 0

        compose = yaml.safe_load(
            (here / 'ws' / 'web' / 'docker-compose.yml').read_text())

        def local(path):
            return os.path.abspath(os.path.join(here, path))
        if isinstance(built, str):
            built = built if '://' in built else local(built)
        else:
            built = {key: local(value) if key == 'context' else value
                     for key, value in built.items()}
        assert compose['services']['app']['build'] == built


#: what is said after the path of a compose networks: with a key that is no
#: string
NO_NAME = "a network's name must be a string: put it in quotes"


#: a box with no networks: key
NO_KEY = object()


def _compose_networks(here: Path, box=NO_KEY, cluster=None) -> str:
    """The compose project with a cluster network ``backend`` (or
    *cluster*), a shared bridge ``shared1``, and *box* as the box's
    ``networks:`` unless it is :data:`NO_KEY`."""
    conf = compose(str(here / 'ws'))
    conf['shared_networks'] = {'shared1': {'bridge': 'br0',
                                           'subnet': '10.10.0.0/24'}}
    web = conf['clusters']['web']
    web['networks'] = copy.deepcopy(cluster if cluster is not None
                                    else {'backend': {}})
    if box is not NO_KEY:
        web['boxes']['app']['networks'] = copy.deepcopy(box)
    (here / 'conf.yml').write_text(yaml.safe_dump(conf, sort_keys=False))
    return str(here / 'conf.yml')


class TestAComposeNetworksName:
    """A docker-compose cluster's ``networks:``, and a box's written as a
    mapping, are keyed by each network's name. YAML reads ``1:`` as a
    number: in a box's mapping it ended ``up``, a command after it began,
    in "argument of type 'int' is not iterable"; a cluster's network named
    so was written out, and no box could name it."""

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('where, box, cluster, what', [
        ('boxes.app.networks', {1: None}, None, 'a number (1)'),
        ('boxes.app.networks', {1: {'ipv4_address': '10.10.0.5'}}, None,
         'a number (1)'),
        ('boxes.app.networks', {'backend': None, 2.5: None}, None,
         'a number (2.5)'),
        ('boxes.app.networks', {True: None}, None, 'a boolean (true)'),
        ('networks', NO_KEY, {1: {}}, 'a number (1)'),
        ('networks', NO_KEY, {'backend': {}, 7: None}, 'a number (7)'),
    ], ids=['box-number', 'box-number-with-address', 'box-one-of-two',
            'box-boolean', 'cluster-number', 'cluster-one-of-two'])
    def test_a_key_that_is_no_string_is_refused_before_anything_runs(
            self, here, fake_shell, captured_logs, where, box, cluster, what,
            verb):
        conf = _compose_networks(here, box, cluster)

        assert _run_cli(['--conf', conf, *verb]) == 2

        assert _errors(captured_logs) == [
            f"clusters.web.{where} has a key that is {what}; {NO_NAME}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('box, cluster, attached', [
        (None, None, None),
        ([], None, None),
        ({}, None, None),
        (False, None, None),
        ('backend', None, ['backend']),
        (['backend', 'shared1'], None, ['backend', 'shared1']),
        ({'backend': None}, None, ['backend']),
        ({'backend': {}}, None, ['backend']),
        ({'shared1': {'ipv4_address': '10.10.0.5'}}, None,
         {'shared1': {'ipv4_address': '10.10.0.5'}}),
        # a number in a list is its name as a string
        ([1], {'1': {}}, ['1']),
        # a name that looks like a number, in quotes
        ({'1': None}, {'1': {}}, ['1']),
        # anything else YAML reads as false is no network either
        (0, None, None),
        ('', None, None),
        # an address on a cluster network is dropped, with a warning
        ({'backend': {'ipv4_address': '10.20.0.5'}}, None, ['backend']),
        # options other than an address are not read
        ({'backend': {'aliases': ['web']}}, None, ['backend']),
        # the implicit network, in either form
        (['default'], None, None),
        ({'default': None}, None, None),
    ], ids=['nothing', 'empty-list', 'empty-mapping', 'false', 'a-name',
            'a-list', 'a-mapping-to-nothing', 'a-mapping-to-empty',
            'an-address-on-a-shared-bridge', 'a-number-in-a-list',
            'a-quoted-number', 'zero', 'an-empty-string',
            'an-address-on-a-cluster-network', 'other-options',
            'the-default-network', 'the-default-network-in-a-mapping'])
    def test_every_form_it_takes_is_attached_as_before(
            self, here, fake_shell, captured_logs, box, cluster, attached):
        fake_shell.on(when=lambda call: True)
        conf = _compose_networks(here, box, cluster)

        assert _run_cli(['--conf', conf, 'up']) == 0

        compose_file = yaml.safe_load(
            (here / 'ws' / 'web' / 'docker-compose.yml').read_text())
        assert compose_file['services']['app'].get('networks') == attached
        assert _errors(captured_logs) == []


#: what a box's networks: is, and a network's options in it, as a line says
NETWORKS_ARE = ("it must be a list of network names, or a mapping of each to "
                "nothing or its options")
OPTIONS_ARE = "it must be nothing or a mapping of its options (ipv4_address: ...)"


class TestAComposeNetworksShape:
    """A docker-compose box's ``networks:`` the compose generator refuses (a
    number, ``true``, a network given a list, a string or a number), and a
    cluster's network given no mapping, ended ``up`` once it had begun, a
    few commands in: the box's in the generator's own line, the cluster's
    in an AttributeError ("'str' object has no attribute 'get'"). Each is
    refused as the config is loaded."""

    @pytest.mark.parametrize('verb', VERBS, ids=[' '.join(v) for v in VERBS])
    @pytest.mark.parametrize('where, box, cluster, said', [
        ('boxes.app.networks', 3, None, f"is a number (3); {NETWORKS_ARE}"),
        ('boxes.app.networks', 1.5, None, f"is a number (1.5); {NETWORKS_ARE}"),
        ('boxes.app.networks', True, None, f"is a boolean (true); {NETWORKS_ARE}"),
        ('boxes.app.networks', datetime.date(2024, 1, 1), None,
         f"is a date (2024-01-01); {NETWORKS_ARE}"),
        ('boxes.app.networks.backend', {'backend': ['ipv4_address: 10.20.0.5']},
         None, f"is a list; {OPTIONS_ARE}: write what is under it as "
               f"'name: ...' lines, with no '- ' before them"),
        ('boxes.app.networks.backend', {'backend': '10.20.0.5'}, None,
         f"is a string ('10.20.0.5'); {OPTIONS_ARE}"),
        ('boxes.app.networks.backend', {'backend': 3}, None,
         f"is a number (3); {OPTIONS_ARE}"),
        ('boxes.app.networks.backend', {'backend': False}, None,
         f"is a boolean (false); {OPTIONS_ARE}"),
        ('boxes.app.networks.shared1', {'backend': None, 'shared1': 'x'}, None,
         f"is a string ('x'); {OPTIONS_ARE}"),
        ('networks.backend', NO_KEY, {'backend': 'bridge'},
         "is a string ('bridge'); it must be a mapping"),
        ('networks.backend', NO_KEY, {'backend': ['driver: bridge']}, A_LIST),
        ('networks.backend', NO_KEY, {'backend': 3},
         "is a number (3); it must be a mapping"),
        ('networks.backend', NO_KEY, {'backend': True},
         "is a boolean (true); it must be a mapping"),
    ], ids=['box-number', 'box-float', 'box-true', 'box-date',
            'box-network-a-list', 'box-network-a-string', 'box-network-a-number',
            'box-network-false', 'box-one-of-two', 'cluster-network-a-string',
            'cluster-network-a-list', 'cluster-network-a-number',
            'cluster-network-true'])
    def test_one_the_generator_refuses_is_refused_before_anything_runs(
            self, here, fake_shell, captured_logs, where, box, cluster, said,
            verb):
        conf = _compose_networks(here, box, cluster)

        assert _run_cli(['--conf', conf, *verb]) == 2

        assert _errors(captured_logs) == [f"clusters.web.{where} {said}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('network', [None, {}, [], False, 0, '',
                                         {'subnet': '10.30.0.0/24'}],
                             ids=['nothing', 'empty-mapping', 'empty-list',
                                  'false', 'zero', 'an-empty-string',
                                  'a-subnet'])
    def test_every_cluster_network_it_takes_is_written_as_before(
            self, here, fake_shell, captured_logs, network):
        """Anything YAML reads as false is a bridge with nothing set."""
        fake_shell.on(when=lambda call: True)
        conf = _compose_networks(here, cluster={'backend': network})

        assert _run_cli(['--conf', conf, 'up']) == 0

        compose_file = yaml.safe_load(
            (here / 'ws' / 'web' / 'docker-compose.yml').read_text())
        assert compose_file['networks']['backend'] == (
            {'driver': 'bridge', 'ipam': {'config': [{'subnet': '10.30.0.0/24'}]}}
            if network else {'driver': 'bridge'})
        assert _errors(captured_logs) == []


#: a lab's topology: nodes r1 and r2 linked
LAB = {'lab_name': 'lab', 'topology': {
    'nodes': {'r1': {'kind': 'linux', 'image': 'alpine:3'},
              'r2': {'kind': 'linux', 'image': 'alpine:3'}},
    'links': [{'endpoints': ['r1:eth1', 'r2:eth1']}]}}

#: what reads the topology: up, provision and `netlab deploy` render it,
#: `netlab ssh` looks the node up in it
READS_IT = [['up'], ['provision'], ['netlab', 'deploy'], ['netlab', 'ssh', 'r1']]


def _lab(here: Path, path: str, value) -> str:
    """The libvirt project with :data:`LAB`, *value* at *path* in it."""
    conf = libvirt(str(here / 'ws'))
    conf['containerlab'] = copy.deepcopy(LAB)
    _put(conf, path, value)
    (here / 'conf.yml').write_text(yaml.safe_dump(conf, sort_keys=False))
    return str(here / 'conf.yml')


@pytest.fixture
def on_path(monkeypatch):
    """containerlab and docker are installed; every command is answered."""
    monkeypatch.setattr(shutil, 'which', lambda name, *a, **k: f'/usr/bin/{name}')


class TestALabsTopology:

    @pytest.mark.parametrize('verb', READS_IT, ids=[' '.join(v) for v in READS_IT])
    @pytest.mark.parametrize('path, value, what', [
        ('containerlab.topology', ['r1'], A_LIST),
        ('containerlab.topology', 'r1', "is a string ('r1'); it must be a mapping"),
        ('containerlab.topology.nodes', [{'r1': {'kind': 'linux'}}], A_LIST),
        ('containerlab.topology.nodes', 2, "is a number (2); it must be a mapping"),
        ('containerlab.topology.nodes.r1', ['kind: linux'], A_LIST),
        ('containerlab.topology.nodes.r1', 'linux',
         "is a string ('linux'); it must be a mapping"),
        ('containerlab.topology.nodes.r1', None, "is empty; it must be a mapping"),
        ('containerlab.topology.nodes.r1', [], "is empty; it must be a mapping"),
    ], ids=['topology-list', 'topology-string', 'nodes-list', 'nodes-number',
            'node-list', 'node-string', 'node-nothing', 'node-empty-list'])
    def test_one_the_lab_cannot_read_is_refused_before_anything_runs(
            self, here, on_path, fake_shell, captured_logs, path, value, what,
            verb):
        conf = _lab(here, path, value)

        assert _run_cli(['--conf', conf, *verb]) == 2

        assert _errors(captured_logs) == [f"{path} {what}"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('path', ['containerlab.topology',
                                      'containerlab.topology.nodes'])
    @pytest.mark.parametrize('empty', [None, []], ids=['nothing', 'empty-list'])
    def test_one_with_nothing_under_it_has_no_node(
            self, here, on_path, fake_shell, captured_logs, path, empty):
        """`netlab ssh` read it as a mapping, and ended in an
        AttributeError; the lab has no node, and says so."""
        conf = _lab(here, path, empty)

        assert _run_cli(['--conf', conf, 'netlab', 'ssh', 'r1']) == 2

        assert _errors(captured_logs) == ["node 'r1' not declared in lab 'lab'"]
        assert fake_shell.calls == []

    @pytest.mark.parametrize('path', ['containerlab.topology',
                                      'containerlab.topology.nodes'])
    @pytest.mark.parametrize('empty', [None, []], ids=['nothing', 'empty-list'])
    def test_one_with_nothing_under_it_is_rendered_with_no_node(
            self, here, on_path, fake_shell, captured_logs, path, empty):
        fake_shell.on(when=lambda call: True)
        conf = _lab(here, path, empty)

        assert _run_cli(['--conf', conf, 'netlab', 'deploy']) == 0

        rendered = yaml.safe_load(
            (here / 'ws' / 'netlab' / 'lab.clab.yml').read_text())
        assert rendered['topology']['nodes'] == {}

    @pytest.mark.parametrize('verb', [['netlab', 'destroy'], ['netlab', 'inspect']],
                             ids=lambda verb: ' '.join(verb))
    def test_what_does_not_read_it_is_not_refused(
            self, here, on_path, fake_shell, captured_logs, verb):
        """`netlab destroy` and `inspect` go by the lab's name: a topology
        they never read does not keep a lab from being torn down."""
        fake_shell.on(when=lambda call: True)
        conf = _lab(here, 'containerlab.topology', ['r1'])

        assert _run_cli(['--conf', conf, *verb]) == 0

        assert _errors(captured_logs) == []


class TestTheShippedBoxmanYml:
    """``data/templates/boxman.yml``, the app config users copy. Its help
    text, a comment, showed ``{{ env_required("VAR") }}``, which the
    rendering ran: with ``VAR`` unset every verb that reads boxman.yml
    stopped on "required environment variable 'VAR' is not set"."""

    @pytest.fixture
    def shipped(self, here, monkeypatch) -> Path:
        for name in ('VAR', 'BOXMAN_SSH_PUBKEY'):
            monkeypatch.delenv(name, raising=False)
        copy_of_it = here / 'boxman.yml'
        copy_of_it.write_text(
            (Path(__file__).resolve().parents[1] / 'data' / 'templates'
             / 'boxman.yml').read_text())
        return copy_of_it

    def test_it_loads_with_each_block_a_mapping(self, shipped):
        from boxman.scripts.app import load_boxman_config

        loaded = load_boxman_config(str(shipped))

        for path in APP_BLOCKS:
            block = loaded
            for name in path.split('.'):
                block = block[name]
            assert isinstance(block, dict), path

    def test_conf_runs_with_it(self, here, shipped, fake_shell, captured_logs):
        conf = _write(here, 'libvirt', 'project', 'shapes')

        assert _run_cli(['--conf', conf, '--boxman-conf', str(shipped),
                         'conf']) == 0

        assert _errors(captured_logs) == []

    def test_its_key_left_unset_is_no_key(self, here, shipped):
        """``- {{ env("BOXMAN_SSH_PUBKEY") }}`` renders as an entry with
        nothing in it, which the key writer ended in a ``TypeError`` on."""
        assert _keys_read_from(shipped, here / 'out' / 'keys') == ([], None)

    def test_its_key_set_is_the_one_key(self, here, shipped, monkeypatch):
        monkeypatch.setenv('BOXMAN_SSH_PUBKEY', A_KEY)

        assert _keys_read_from(shipped, here / 'out' / 'keys') == (
            [A_KEY], f'{A_KEY}\n')
