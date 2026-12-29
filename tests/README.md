# Tests

Tiers (markers in `pyproject.toml`): `unit`, `smoke`, `regression`, and
`integration` (needs Docker + /dev/kvm — run via the disposable test-runner
VM, `make help`). A default `pytest` run excludes `slow` and `integration`
via `addopts`. Shared fixtures live in `conftest.py`.

## How a test gets its tier

A test belongs to a tier: `unit`, `smoke`, `integration` or `slow`. Mark a
smoke, integration or slow test yourself, with `pytestmark` at the top of
the file or a decorator on the test. A test that names none of the four is
marked `unit` when it is collected, by `pytest_collection_modifyitems` in
`conftest.py`. So a new unit test file needs no `pytestmark`, `-m unit`
selects every fast test, and `-m "not unit"` selects only the smoke,
integration and slow ones. An explicit `pytest.mark.unit` still works and
changes nothing.

`regression` is a separate axis: it says why a test exists and goes with
any tier, so a test marked only `regression` is a unit test.

The default run is not affected: it is still everything that is not `slow`
or `integration`.

## Shared helpers: `conftest.py`

Besides fixtures, `conftest.py` has plain functions, imported by name as
`from conftest import make_bare_manager`:

- `make_bare_manager(config=None, session=None)` — a `BoxmanManager` built
  without its constructor, so no config file is read. It always has
  `config`, `config_path` (None), a mocked `logger`, `_netlab` (None), the
  `local` runtime and a projects cache.
  Given a `session`, it installs it as `mgr.provider = session` does, which
  also registers it for the project's primary provider type. Use it in
  place of `BoxmanManager.__new__`, unless the test needs a real logger or
  a manager with nothing set at all.
- `project_context(project="demo", config_path=None, runtime_name="local",
  cache=None)` — the `ProjectContext` a session or a `Network` is given, for
  a test with no manager to ask (`manager.project_context()`). The runtime
  is a real one; the cache is a mock unless one is given.
- `_result(stdout="", ok=True, stderr="", return_code=0)` — what a mocked
  command returns. Some test files keep a `_result` of their own that is a
  different function (`ok` first, a return code derived from `ok`, or no
  `return_code` or `failed` at all, which then read as truthy mocks). The
  code under test can tell them apart, so check before swapping one for
  the other.
- `_run_cli(argv)` — run `main()` in-process and return its exit code; a
  `SystemExit` without an integer code counts as 0.
- `domain_uuid`, `domain_listing` — what `virsh list` prints for test
  domains, worded by the flags it is given as virsh words it: `<uuid>
  <name>` lines for `--uuid --name`, one of the two for one flag, its table
  for neither.

## docker, virsh and sudo are for the integration tier only

Around every test not marked `integration`, `conftest.py` puts fakes of
`docker`, `virsh` and `sudo` first on `PATH`. A fake runs nothing: it records
the call and exits 1, and the test then fails at teardown with the calls it
made. The real commands act on the machine running the tests — its
containers, its libvirt domains and networks, or as root — so a default-tier
test that reached them passed or failed depending on the host, and some
could stop a container or write to a domain (#214). Answer the command with
`fake_shell` (below), or mark the test `integration`. A test that runs a fake
on purpose takes the calls back with the `host_commands` fixture.

## A stop that a test began ends with the test

`boxman.utils.shell` stops the commands of every thread on a Ctrl-C or a
stop signal, and on `stop_commands()` (a scan leaving on a Ctrl-C). The stop
ends when the main thread next runs a command. A test whose commands are
faked runs none, so a stop it began stayed on for the tests after it, and the
first of those to run a real command on another thread got a
`KeyboardInterrupt` that ended the session: one order of two test files
passed and the other did not.

`conftest.py` checks it as each test ends, after its fixtures are torn down.
A test that leaves the stop on fails at teardown with the names of what is
still set, and the stop is ended there so the next test starts without it.
A test that begins a stop ends it itself, in a `finally`:
`shell._end_stop()`. The guard's own tests are
`tests/test_stop_flag_guard.py`.

## The commands boxman runs: `fake_shell`

boxman starts a process in two places: `boxman.utils.shell._run`, which is
under `run()` and `run_stoppable()` whatever name a module imports them by
(`run`, `_shell_run`), and `subprocess.run`. The `fake_shell` fixture
(`fakes/shell.py`) stands at both. A test gives a command's answer by the
words of its argv and reads back what was run:

```python
def test_the_disk_is_made_before_the_install(fake_shell):
    fake_shell.on("qemu-img", "create")
    fake_shell.on("virt-install", stderr="no kvm here", code=1)

    assert vm.create() is False

    assert [call.program for call in fake_shell.calls] == [
        "qemu-img", "virt-install"]
    assert fake_shell.ran("qemu-img").command.endswith(" 20G")
```

- `on(*words, stdout=, stderr=, code=, raises=, does=, when=)` is for the
  commands whose program is the first word and that have the other words in
  that order: `on("virsh", "domstate")` is for
  `virsh -c qemu:///system domstate vm01`. Of two answers for one command,
  the one given with more words wins, then the one given last, so a test
  can give another answer than its file's default. In a `with` block, the
  answer is withdrawn at its end. `when=` narrows an answer: it is asked
  about one command at a time, with `call.argv` that command, so on a line
  of several it is asked about the command the words are, not the first.
- What a command prints (`stdout=`, `stderr=`, or what `does=` returns) is
  text, or the bytes themselves. Bytes come back as the real call hands
  them back: unchanged from a `subprocess.run` that did not ask for text;
  decoded with the call's `encoding` and `errors`, and every newline made
  `\n`, from one that did; and from boxman's own runner as invoke decodes
  them, which replaces what does not decode.
- What wraps a command is taken off before it is matched and kept on the
  call (`call.wrappers`, `call.sudo`, `call.container`): `exec`, `sudo`,
  `docker exec <container>`, `sh -c`. A command is found inside a line of
  several (`cd dir && guard || exit 97; qemu-img create ...`).
- `calls` has every call in order; `ran(*words)` is the one call that
  matches, `runs(*words)` all of them. A call has `command` (the line as
  boxman built it), `argv`, `program`, `kwargs` and `via`.
- A command no answer was given for fails the test at once, naming it. It
  is not run, and it is never answered as though it had worked. If the
  code under test swallows the failure, the test fails when it ends.
- An answer can refuse its command: an `AssertionError`, or `pytest.fail`,
  out of what `does=` calls, or given as `raises=`. It is raised where the
  command was run, and the call is kept in `unexpected` with what refused it
  (`call.refused`), so the test fails when it ends even if the code under
  test caught it. Any other exception an answer raises is what running the
  command raised: an `OSError` for a program that is not there, a timeout.
- It fails as the real runner does: `invoke.exceptions.UnexpectedExit`
  unless the command was run with `warn=True`, `CalledProcessError` with
  `check=True`.
- `subprocess.run` is answered for calls from boxman's modules only. The
  test's own, pytest's and a library's are really run.
- A helper that has no fixture to ask for uses `with FakeShell() as shell:`.

Do not patch a module's own name for the shell function
(`boxman.providers.libvirt.direct_vm._shell_run`,
`boxman.providers.libvirt.import_image.run`): such a test breaks when src
renames or merges the name, which says nothing about what it tests. Many
files still do. A test that still patches `invoke.run` keeps its stand-in
for `run()`, so a file can be moved over a test at a time.

## `HOME` is the test's own

`conftest.py` gives every test outside the integration tier an empty `HOME`
of its own, and an `XDG_CONFIG_HOME` inside it. boxman keeps its app config
in `~/.config/boxman/boxman.yml` and writes a default one where there is
none, so a test that ran a command without `--boxman-conf` used to read the
developer's file, and on a machine without one left one behind. A test that
needs something under `~` writes it there first; one that sets `HOME`
itself keeps its own. Nothing a test does may depend on, or change, the
real home, the directory pytest was started from, or the machine's temp
directory.

The `HOME` is set before any of the test's fixtures is set up, as the fake
`docker`, `virsh` and `sudo` are, so a class- or module-scoped fixture does
not see the real one either: it is set up under the `HOME` of the test that
is first to ask for it. It is still shared, and the next test that uses it
has another `HOME`, so a fixture wider than a test keeps its files under
`tmp_path_factory`, not under `~`.

A test marked `integration` keeps the `HOME` it was started with, from the
setup of its widest fixture to that fixture's teardown. That tier provisions
real VMs and containers under `~/workspaces`, `~/boxman-templates` and
`~/.cache/boxman`, on the disposable test-runner VM, and its tests find what
a fixture provisioned by expanding the same `~`.

## Shared test doubles: `tests/fakes/`

A double that more than one test file uses lives in the `tests/fakes/`
package, one module each:

- `fakes.shell` — `FakeShell` and the `fake_shell` fixture: the commands
  boxman runs, answered by the test (above).
- `fakes.shell_doubles` — `shell_answered_by(run)`: stands a test's own
  double that takes a command line and returns what it prints and exits
  with (`FakeHost.run`, or one a file keeps for itself) at the fake shell,
  for a block. Use it in place of a patch of a module's `_shell_run`. A
  double refuses a command it does not know with an `AssertionError`, which
  fails the test even where the code under test catches it.
  `answered_by(fake_shell, run)` does the same for a test that has the
  fixture. `shell_answering(stdout=, stderr=, code=, raises=)` is a block
  in which every command has that one answer, in place of a patch with a
  `return_value`. Each takes the words of a command first, as `on()` does
  (`shell_answering("oras", "push", stdout=...)`), and then answers those
  commands only: anything else boxman runs fails the test. A double written
  for `subprocess.run` is given the command's words in place of its line
  with `argv=True`, and they stay the same when its caller moves to
  boxman's own `run()`. A double that looks at the head of the line does
  not see through the `exec` that `run_stoppable` adds: give those commands
  their answer by words (`fake_shell.on("curl", ...)`), which does.
- `fakes.libvirt_host` — `FakeHost`, a libvirt host at the level a command
  reaches the shell: backing chains, pools, the host-wide in-use scan. It
  answers a read by its flags, as the real command does (`pool-list` lists
  an inactive pool only with `--all`, and prints its table without
  `--name`): a fake that prints the same whatever it is asked lets a flag
  dropped in `src/` pass every test.
- `fakes.libvirt_pools` — `FakePools`, `virsh` for storage pools and the
  domains that name them.
- `fakes.libvirt_cdrom_domain` — `FakeDomain`, one domain and its CD-ROM
  drives, live and persistent.
- `fakes.sessions` — `session_double(provider_type, provider_config)`: a
  double of a provider's session, made from the class `PROVIDERS` builds for
  it. A member the class does not have raises `AttributeError`, and a call
  its method would not take raises `TypeError`; `provider_config`, `uri` and
  `use_sudo` are a real config surface. A session double is one of these,
  never a bare `MagicMock()`, which answers any name and any call. A test
  whose manager holds two providers' sessions takes a double of each.
  `test_provider_contract.py` holds each session class to the
  `ProviderSession` protocol and to what its spec's capabilities imply.
- `fakes.ssh_lab` — `Lab`, a bare manager with one cluster and a double of
  the libvirt session, for tests that run the ssh flow.
- `fakes.vm_diff` — a `diff_vm` result with nothing changed.

Import them by bare name, as `from fakes.libvirt_host import FakeHost`.
`tests/` has no `__init__.py`, so pytest puts it on `sys.path`; it is the
same arrangement that makes `from conftest import ...` work. Do not import
them as `tests.fakes...`: that loads a second copy of the module, and
`fakes.libvirt_pools` keeps state in its own.

Each double models one family of scenarios, and fails the test on a call it
does not model. That strictness is part of what its tests check, so the
doubles are kept apart, not merged into one. A double only one file uses
stays in that file; when a second file needs it, move it here.

## The integration tier's VM

The integration tier runs on the disposable test-runner VM
(`data/dev/test-runner/`, `make test-vm-up`). The VM is cloned from a base
template that is reused however old it is, so `make test-vm-up` ends by
checking that the VM has what the tier needs (`make test-vm-check`:
`containerlab` and `oras` at the versions the VM's config pins,
`virt-sysprep`, `docker`, the disk that config gives it, `/dev/kvm`). When
the check fails for a tool or the disk, the template predates the config:
`make test-vm-destroy`, then `make test-vm-up rebuild=1`.
`data/dev/test-runner/README.md` has the details. The check's own tests
(`tests/test_runner_vm_check.py`) run the script and the two make targets
with stand-ins for the tools.

## What a lab box is for

The box tier checks a box's VMs: ssh, host keys, disks, NICs, CPU, memory,
hostname. A lab box (a containerlab router or switch on a shared bridge) can
pass all of that while nothing crosses the lab. So the tier has one more
test, `test_the_lab_does_what_its_box_says`, run in the box's one provision.
It goes by a table, `LAB_CLAIMS` in `tests/test_provision_boxes.py`: what each
lab box's own `conf.yml` says can be reached, and what cannot. A box that is
not in the table is skipped there, with the reason.

Four files in the default selection hold the boxes' configs to what makes a
lab work, with no hypervisor:

- `tests/test_boxes_lab_links.py`: a lab node reaches a shared bridge through
  a `kind: bridge` node, not `host:<bridge>`; the veth on the bridge has a
  name the host's own network config does not adopt (not `eth…` or `en…`).
- `tests/test_boxes_guest_network.py`: no template has a `network:` in its
  `cloudinit:` user-data, where cloud-init ignores it; the routed boxes'
  per-MAC config is under `cloudinit_network_config:`, with a catch-all for
  the template VM that sorts after the MAC blocks.
- `tests/test_provision_boxes_lab.py`: every lab box of the tier is in
  `LAB_CLAIMS`, a routed box's rows are the ones its config declares, and each
  kind of claim fails when the lab does not do it.
- `tests/test_boxes_srlinux.py`: an SR Linux node's startup config, rendered
  as boxman hands it to containerlab, has no `'` or `"` in a comment, and no
  `set` line inside a string (`sr_cli` reads a quote as opening a string even
  on a `#` line, across lines, and what is inside is not run); it sets no
  `system ssh-server admin-state` without naming a server (SR Linux 24.3 and
  later refuse the line, and with it the whole file); its `type:` is spelled
  with a dash (`ixr-d3l`). It does not check SR Linux's syntax beyond that.

## Dead base-image URLs

The example boxes pin point-release cloud images and ISOs, and mirrors
delete those once a release is superseded (Rocky does it on every minor
release). Where the publisher keeps an archive the boxes pin that: Rocky's
vault, which has every minor release but the current one, and Ubuntu's
`cloud-images-archive`. Arch keeps a dated image for about three months and
nothing longer, so `tiny-libvirt-arch-cloudinit` goes dead that often; its
`conf.yml` says when and how to move it on (`doc/image-management.md`).
`make check-box-images` renders every `boxes/**/conf.yml`, probes
each template `image.uri` and `isos:` `uri` without downloading it, and
exits non-zero if any is dead. It tells `gone` (404/410: update the uri and
its checksum) apart from `unreachable` (DNS, timeout, refused connection).
Narrow it with `make check-box-images boxes="boxes/<box> ..."`. It needs
network but no libvirt, and it downloads nothing, so it is safe to run on the
host as well as in the test-runner VM.

The provisioning tier (`tests/test_provision_boxes.py`) runs the same probe
before `create-templates` and fails a box whose image is gone with a message
naming the template and URL, rather than a download error deep in the log.
It still fails rather than skips, so a dead image cannot leave CI green.
The checker's own unit tests (`tests/test_check_box_images.py`) mock HTTP.

## Talos driver matrix

The Talos box keeps four driver contract checks in the default selection.
Run `python -m pytest -m slow tests/test_talos_unattended_driver.py` for the
remaining failure/recovery cases, which spawn many short processes. CI runs
them in a job of their own when the box, its tests or anything under
`src/boxman/` changes, four at once: that job installs `pytest-xdist`, and
where you have it `-n 4` does the same.
It uses fakes and the host-command guard; it needs no VMs or network.
