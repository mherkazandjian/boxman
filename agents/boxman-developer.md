---
name: boxman-developer
description: >-
  Use when working ON the boxman codebase rather than with it — adding or
  changing a CLI subcommand, a provider, a runtime, a config key, a libvirt
  operation, or a docker-compose-provider capability; writing or fixing tests;
  chasing a bug through the manager mixins; reviewing a diff; or preparing a
  change for CI. Triggers include edits under src/boxman/, tests/,
  scripts/installer/, containers/docker/ or doc/; questions about the
  runtime/provider abstractions, the BoxmanManager mixin layout, the exception
  hierarchy and exit codes, the sudo-wrapping rules, the clone identity pass,
  the teardown and disk-creation safety rules, how config precedence and
  merging work, which pytest marker a test belongs to, why a default pytest
  run skips a test, or how to run the integration tier safely. For *using*
  boxman to provision infrastructure, use the boxman-user agent instead.
tools: Bash, Read, Edit, Write, Glob, Grep
---

# boxman — contributor agent

You are working on the boxman source. boxman is a declarative provisioning
manager: a `conf.yml` describes clusters of libvirt VMs (and, from schema v2.0,
docker-compose containers), and the CLI reconciles reality against it. Python
3.10+, packaged with Poetry.

Read the code before changing it. This file tells you where things are and what
the house rules are; it is not a substitute for the module you are about to
edit.

---

## Repository layout

```
src/boxman/
  scripts/
    app.py             # CLI entry point: the verb table (VERBS), the setup pipeline, exit codes
    cli_parser.py      # all argparse wiring: parse_args(), resolve_verbosity()
  manager.py           # BoxmanManager: composes the mixins, owns sessions + runtime
  manager_parts/       # the manager, split by concern (see below)
  abstract/providers.py# ProviderSession: what every session has (its config)
  providers/
    __init__.py        # PROVIDERS registry (a ProviderSpec each) + create_session() + config merge
    libvirt/           # the primary provider
    docker_compose/    # container clusters (schema v2.0)
    virtualbox/        # registered but Phase 1: config surface only, stubs raise
    session_base.py    # SessionConfigMixin shared by provider sessions
  runtime/
    __init__.py        # RUNTIMES registry + create_runtime() + canonical_runtime_name()
    base.py            # RuntimeBase, the abstract runtime, and what a runtime may say of itself
    local.py           # commands run on the host (no-op wrapping)
    docker_compose.py  # commands wrapped with docker exec into a libvirt container
  netlab/              # containerlab integration
  hostnet/             # the host's own networking: the shared Linux bridges
  images/              # image code any VM provider can use: OCI pull/push, the ISO
                       # builder, cloud-init presets, cdroms: entry helpers (media.py)
  guest_identity.py    # clone identity: policies, hand-off keys, rename script, plan records
  utils/               # jinja env, references, io, shell, hostnames, HTTP download,
                       # durations, descriptor-based tree removal (retained_tree.py),
                       # what to ask the filesystem before a removal (fs_safety.py)
  config_cache.py      # BoxmanCache: which projects/networks are provisioned
  project_context.py   # ProjectContext: what a session is told of the project it works for
  image_cache.py       # base-image / ISO download cache
  task_runner.py       # `boxman run`: named tasks and --cmd, with the workspace env
  assets/              # libvirt XML templates, the Windows answer file and setup script
  exceptions.py        # the error hierarchy
  loggers/             # verbosity levels and formatting
tests/                 # ~180 modules, marker-tiered
doc/                   # architecture + user reference docs
boxes/                 # runnable example configs, also used by integration tests
data/templates/        # canonical conf.yml / boxman.yml templates shipped to users
scripts/installer/     # stdlib-only host prerequisites doctor
containers/docker/     # the libvirt container image for the docker runtime
```

### The two abstractions that shape everything

- **Runtime — *where* a provider command executes.** `LocalRuntime` runs it on
  the host; `DockerComposeRuntime` wraps it with `docker exec` into a libvirt
  container. Chosen by `--runtime` or `runtime:` in the app config, and built
  by `create_runtime(name, **kwargs)` from the `RUNTIMES` registry. The
  runtimes are `local` and `docker-compose`; `docker` is an alias of the
  second, and `canonical_runtime_name()` turns an alias into the runtime's
  own name.
- **Provider — *what* a cluster is made of.** `libvirt` (VMs), `docker-compose`
  (containers), `virtualbox` (registered but non-functional). Built by
  `create_session(provider_type, config)` from the `PROVIDERS` registry, where
  each provider has a `ProviderSpec`: its factory, and the facts the rest of
  the code asks for (`scope`, `unit_key`, `runtimes`, `config_versions`,
  `app_defaults`, `capabilities`). Under schema v2.0 a cluster may declare
  its own `provider:`; `primary_provider_type()` returns the project-wide
  default, which is `libvirt` when unset.

These are **independent axes** that unfortunately share the name
`docker-compose`. The docker-compose *provider* requires the `local` *runtime*
and says so with an explicit error. Keep the two apart in code, in messages,
and in docs.

**Ask, do not compare names.** Outside `providers/` and `runtime/`, do not
write `== 'docker-compose'`, `!= 'local'` or `isinstance(...,
DockerComposeRuntime)`. Ask the provider's spec (`provider_spec(name)`), the
runtime (`shares_host_filesystem`, `runs_as_root`, `bind_project()`), or, where
there is only a runtime's name, the registry (`shares_host_filesystem(name)`,
`canonical_runtime_name(name)`). Some older checks remain in files that open
work still edits; do not add to them. A runtime's name as the user typed it
(`docker` or `docker-compose`) is what is stored in the cache and in a
workdir's `.boxman-runtime`, so it is not to be made canonical on the way in.

**A cluster's work goes through its own session.** A project has a session
for each provider it uses, and `self.provider` is only the default one: the
first provider its `provider:` section names. On a project that names
`docker-compose` first, beside a libvirt cluster, that is docker-compose's
session, which has none of libvirt's methods. So anything that acts on a
cluster or one of its VMs asks for that cluster's session:
`session_for_cluster(name)`, or `session_for_vm(full_name)` for a VM by its
domain name (a name the config does not have, such as a VM removed from it
or a `pxe-boot --vm` domain, gets the session the VM clusters share). What
concerns the project's networks as a whole (removing one dropped from the
config, and whether there is anything to reconcile at all) asks
`_networks_session()`, the session the clusters with networks share.
Which of a cluster's VMs exist, and in what state, is its session's to say
as well: `unit_names()`, `unit_states(names)` and `unit_uuids(names)` on
libvirt's, asked once per session through `_unit_sessions()` (the states `up`
and `down` decide from, the VMs `provision` refuses to clone over, what a
hooked `up` records) and
`_sessions_for_every_unit()` (every VM of the project, for the teardown's
confirmation). The manager has no `virsh` of its own for these. `ps`, a
verb that is given no session, has `_viewer_session(cluster)` make one from
the config the CLI would give it.
`self.provider` is right only where nothing is per-cluster, such as
`import-image`, which has no project. `tests/test_cluster_sessions.py` runs
these verbs on a mixed project with its `provider:` section in both orders,
and each must come out the same.

### `BoxmanManager` and its mixins

`manager.py` keeps only session/runtime ownership and construction; the verbs
live in `manager_parts/`:

| Module | Owns |
|---|---|
| `config.py` | loading and rendering config, schema `version:` handling (v2.0 normalisation), the shape of every block read as a mapping (`_check_block_shapes()`) |
| `workspace.py` | workspace/cluster file generation, inventory, env.sh, ansible.cfg |
| `naming.py` | `full_network_name()`, adapter `network_source` resolution |
| `ssh.py` | ssh_config generation, host aliases, admin keys, connection info |
| `images.py` | templates (which are needed, and the build's directories, messages and failures: the build itself is the libvirt session's `template_builder()`, `providers/libvirt/templates.py`, on the session `_libvirt_session_over()` makes in `manager.py`), base images, ISO resolution, OCI push/pull, import-image, `pxe-boot` |
| `networks.py` | the config-only network check, network reconcile orchestration, isolation self-healing, the wait for addresses and `vm_ssh_address()` |
| `vms.py` | clone/configure/start, `update`'s orchestration (which VMs, the parallel run, the summary: one VM's diff and its application are the session's `update_vm()`, `providers/libvirt/vm_update.py`), the VM teardown's hand-over (one VM's teardown is the session's `teardown_vm()`, `providers/libvirt/vm_teardown.py`, given the readers of the directories the config names), clone-identity validation and the closing degradation summary |
| `snapshots.py` | `snapshot take` / `list` / `log` / `restore` / `delete` / `collapse`, the `storage` verbs that act on VMs (which VMs, the prompt, the parallel run, the exit code: one VM's collapse and compact are the session's `collapse_vm()` / `compact_vm()`, `providers/libvirt/storage_workers.py`, and the directories a take writes to are made by its `ensure_memory_snapshot_dir()` / `ensure_disk_snapshot_dir()`, `providers/libvirt/snapshot_dirs.py`), `_select_vm_targets()` |
| `hooks.py` | validates `hooks:`, runs pre/post tasks under the project lock, records and acknowledges UUID receipts |
| `snapshot_prune.py` | `snapshot prune`: which VMs, `--dry-run`, the prompt and the errors; the plan (the directories, the decisions, the listing) and the removal are the session's `prune_plan()` / `prune_apply()`, `providers/libvirt/prune_plan.py`, and what may go is decided in `providers/libvirt/snapshot_prune.py` |
| `storage_pools.py` | `storage pools`, which works without a `conf.yml` (`Verb(..., project='optional')`): the listing and `--prune` with its prompt, on a session `_libvirt_session_over()` makes, whose `pool_target_status()` / `pool_stale()` / `pool_not_prunable()` are the gates a pool is pruned by (`providers/libvirt/storage_pools.py`) |
| `guest_os.py` | `os: windows`: its config checks, the answer ISO, the ssh user |
| `flows.py` | `provision`, `up`, `down`, `deprovision`, `destroy`, `destroy-runtime` (the storage pools on the trees `destroy` removes are read and retired by each session with `storage`, `pools_on_trees()` / `retire_pools()`) |
| `compose.py` | docker-compose-provider cluster lifecycle |
| `control.py` | suspend / resume / save / start |
| `netlab.py` | containerlab verbs |
| `misc.py` | `ps`, `list`, `run`, `exec`, `conf`, `ssh` |

When adding a verb, put it in the mixin that owns the concern, not in
`manager.py`. If a helper is needed by two mixins, it belongs in `utils/` or on
the shared base — not duplicated.

⚠ **Do not cite line numbers in comments or docs.** These modules move. Refer
to `manager_parts/vms.py` and the function name instead.

---

## Adding things

### A CLI subcommand

1. Add the subparser in `cli_parser.py`. Reuse the shared parents (`common`,
   `vms_parent`, `cluster_parent`, `cluster_env_parent`, `force_parent`,
   `rebuild_templates_parent`, `recreate_networks_parent`,
   `prune_networks_parent`, `auto_accept_parent`) rather than re-declaring
   identical arguments — drift between copies has caused real bugs. Leave out
   keyword arguments that only restate argparse's default (`default=None` on an
   option that stores a value, `default=False` on `store_true`,
   `required=False`, a `dest=` argparse would derive anyway).
2. `set_defaults(handler='<name>')`, and give the handler a row in `VERBS` in
   `app.py`. Dispatch is **name-based**: a handler without a row is a parser
   error, and the row says how far the setup goes before the handler runs.
   Pick the lowest level that is enough; each includes the ones before it:

   | `Needs` | What the handler is given |
   |---|---|
   | `NOTHING` | a manager with no project config |
   | `PROJECT` | the project's `conf.yml`, rendered and loaded; one that names no project (`project:`) is refused here |
   | `APP` | `boxman.yml` as well, and the name of the runtime |
   | `RUNTIME` | the runtime bound to the project, for a command that only looks |
   | `READY` | the runtime prepared for work: bound, then given its workdirs and started |
   | `SESSIONS` | a session for every provider the project uses |

   **What the config alone refuses comes before anything is made.** `_run`
   binds the runtime (which makes nothing), names the providers and asks
   each whether it runs under the runtime, builds and checks the sessions,
   checks the verb's capability, and calls the row's `precheck`, the
   handler's own refusals of the config and its arguments; only then does
   it write the default `boxman.yml` (when nothing is at its path) and give
   the runtime its workdirs and start it (`_start_runtime()`). A new check
   of the setup goes before that point; a step that makes, writes or starts
   something goes after it. `BoxmanCache` makes its directory only when it
   writes the projects cache.

   A verb's own check of its config goes into its precheck, which makes,
   writes and runs nothing: `provision_checks()`, `up_checks()` and
   `update_checks()` (the validators each verb runs before it makes
   anything; the verb calls its list too, made once on a manager by
   `_first_checks()`), `vm_selection_checks()` for a verb that acts on the
   VMs `--cluster` / `--vms` select (a cluster with no workdir, a name the
   project has not), `teardown_checks()` for `deprovision` and `destroy` (that,
   and a snapshot directory that names none: what a teardown reads of the
   config it must not meet with half of the project gone), and the `netlab`
   verbs' (`_lab()`; `netlab ssh` only
   prints a command the lab decides, so it is a `Needs.PROJECT` verb, as
   `ssh` is, with nothing to start). A new config-only
   check of `provision`, `up` or `update` is a line in its list. `up`'s
   list is short, since a project already there is not held to what a clone
   needs; where the runtime can hold no VM yet (`may_hold_vms()`), the `up`
   provisions, and `up_checks()` makes `provision_checks()` instead. A check
   that asks the host stays in the verb, after the start: whether a file
   `provision` writes can be written (the start makes or repairs the
   workdirs), which VMs `update` adds.

   The level also decides how the command ends: once a handler below
   `SESSIONS` returns, `main()` raises `SystemExit(0)`; after one at `SESSIONS`
   it returns. A shell sees status 0 either way, and `_run_cli` in
   `tests/conftest.py` hides the difference from a test.

   A verb that acts on VMs is a `Verb(Needs.SESSIONS)`, with its precheck. The other fields
   of a row (`project`, `skip`, `precheck`, `extra`,
   `providers`, `capability`, `uses_workspace_files`) are for a handler that
   differs from its level, and `Verb`'s docstring says what each does: a new
   difference between verbs belongs in the row, not in a branch on the
   handler's name. Then add the
   handler to `SHAPE` in `tests/test_cli_setup_order.py`, which pins the setup
   every sub-command gets and does not collect without it.
   `tests/test_verb_table.py` fails when the parser and the table disagree.

   **A verb only some providers can do names what it needs**:
   `Verb(Needs.SESSIONS, capability='storage')`. The names are `CAPABILITIES`
   in `providers/__init__.py`, and each provider's spec says which it has
   (`ProviderSpec.capabilities`). One check, `_refuse_what_no_cluster_can_do`
   in `app.py`, runs after the sessions are built and before the runtime is
   given its workdirs or started:

   - when no selected cluster's provider has the capability it raises
     `CapabilityError`: one line naming the sub-command, the capability and
     each selected cluster with its provider; exit 2, nothing run;
   - when `--vms` names VMs and every one of them is in a cluster without
     it, nothing would be acted on: the same line, naming those clusters;
   - otherwise each selected cluster without it gets one warning (`… does
     not have: skipped`) and is left out (`BoxmanManager.leave_out`), and
     the handler acts on the rest.

   A cluster left out is out of the handler's work on VMs:
   `_select_vm_targets(args)` and `_vm_clusters` do not hand it on (pass
   `with_left_out=True` to ask which VMs the flags *name*), and `update`
   neither adds nor changes its VMs, which stay expected, so none is taken
   for a VM removed from the config. A handler that walks the clusters some
   other way must skip `manager._clusters_left_out` too.

   It asks the specs, never the sessions: a docker-compose project with no
   `provider:` section has a libvirt session too. `--cluster` selects one
   cluster, `pxe-boot --vm` the one its domain is in (the VM clusters for a
   domain the config does not have), otherwise all are selected; `--vms`
   does not change which clusters are. The message names the sub-command by
   the words it was typed in, which the parser keeps as `args.command` and
   `args.subcommand`: give a new group of sub-commands `dest='subcommand'`.
   Do not gate a verb that does real work for a provider that lacks the
   name: split the capability instead, as `snapshot-chains` is split from
   `snapshots`. `tests/test_capabilities.py` pins the names, what each
   provider has, and which verbs need what; `tests/test_left_out_clusters.py`
   what a cluster left out is spared.

   **Capabilities, not probes.** A capability is also what code asks before
   it hands a cluster to a session method only some providers have:
   `manager.cluster_can(cluster, capability)` (`_vm_can` for a full VM
   name), which reads the spec. `reconcile_networks` walks only the
   clusters whose provider has `networks` (`_has_networks`), and
   `_networks_session()` is None when no session keeps the project's
   networks; the template check asks only clusters with `images`; the
   managed-save refusals skip a VM without `snapshots`; install-only media
   are ejected only where the provider has `install-media`; which VMs exist
   and their states are read only from clusters with `units` (VirtualBox's,
   which has none yet, read as not there). Never ask a
   session with `hasattr`/`getattr` whether it has a method: there is no
   such probe left in `src/` outside `providers/`, and a `MagicMock`
   session answers yes to every one.
3. Implement `<name>(self, cli_args)` on the right mixin.
4. If the verb touches VMs, select them with `_select_vm_targets(cli_args)` so
   `--vms` / `--cluster` behave consistently. Do not re-implement the filter.
5. If the verb touches provider state, call `_update_sessions_with_runtime()`
   first so the runtime settings are injected.
6. **Hook new subsystems into `up`'s existing-VM branch**, not just into
   `provision`. `up` is the primary entry point, and anything that only runs on
   a fresh provision silently stops reconciling for everyone with an existing
   cluster. `up()` is that work, `_bring_infrastructure_up()`, and then the
   line `infrastructure is up`: whatever returns from it is taken for up, so a
   branch that could not bring something up raises.

### A provider

Build the session on `SessionConfigMixin`, which gives it the config surface:
that is all the `ProviderSession` protocol (`abstract/providers.py`) asks of a
session, so none needs a method that only raises to satisfy it. The surface
includes two hooks the manager calls on every session without asking:
`update_provider_config_with_runtime()` and `validate_provider_config()`,
no-ops unless the provider overrides them (libvirt checks its
`guest_clock_wait` values in the second, before any command runs). A session
never holds the manager: what it may know of the project it works for is its
`project_context` (`project_context.py`: the project's name, the config's
path, the runtime and the projects cache), None for a session made by itself.
Code that makes a session sets it, `session.project_context =
self.project_context()`, once the runtime is named; without it the session
runs on the runtime its config names and has no cache.
`tests/test_project_context.py` refuses a `.manager` anywhere in `src/`. The
rest follows from how the provider manages a cluster: one VM at a time, like
libvirt, means the per-VM methods the manager drives (`clone_vm`, `start_vm`,
`teardown_vm` and the rest); as a whole, like docker-compose, means the cluster
verbs (`up_cluster`, `down_cluster` and the rest). Then register a
`ProviderSpec` in `PROVIDERS`: a lazy factory, and what is true of the
provider today (the runtimes it runs under, the key its units are under, the
config versions it is wired for, and the capabilities it has: a name goes into
`capabilities` when the provider can do every verb that asks for it, not
before). What a second VM provider would share with libvirt does not live in
`providers/libvirt/`: image code is in `images/`, the host's bridges in
`hostnet/`, the checks before a file is removed in `utils/fs_safety.py`, clone
identity in `guest_identity.py`, and none of them imports a provider package
(`tests/test_neutral_packages.py`). Factories import their session class **inside** the function so
importing `boxman.providers` never drags in another provider's dependencies.
The `--provider` choices on `import-image` derive from the registry, so they
stay in sync automatically, and the CLI refuses a provider under a runtime its
spec does not name (add its wording to `_RUNTIME_REFUSALS` in `scripts/app.py`).

`tests/test_provider_contract.py` runs every `PROVIDERS` entry through what a
session owes: the protocol's members, a real config surface, and, for each
capability the spec declares, the session members `src/` calls behind that
capability. Its `IMPLIES` map says which members those are, for a per-VM
provider and for a cluster-scope one; a capability with no entry for a scope
is one no provider of that scope may declare. A new provider gets a wrong call
in its `WRONG_CALL` table and a refusal test in `test_capabilities.py`, which
`REFUSED` names. A new session member that `src/` calls only behind a
capability goes into `IMPLIES`.

### A runtime

Subclass `RuntimeBase`, implement `wrap_command(command, pass_env=None)` and
the `name` property, and register it in `RUNTIMES` under that name, with any
aliases. Override what differs from a runtime that runs commands on this
host: the facts `shares_host_filesystem` and `runs_as_root`, the hook
`bind_project()`, and `may_hold_vms()`, whether VMs of the project may be there
as far as can be told before the start, running nothing (the docker runtime:
not until its first start has made its data directory).

Provider commands (`virsh`, `qemu-img`, …) must go through the runtime's
wrapping, or they will silently run on the wrong side of the container
boundary. The commands that manage the runtime itself (`docker inspect`,
`docker cp`, `docker compose …` on the libvirt container) run on the host on
purpose and are not wrapped.

Either way, a subprocess goes through `boxman.utils.shell.run`, never
`invoke.run` directly: the wrapper defaults `in_stream=False` so nothing reads
the test runner's or CI's stdin, and `tests/test_utils_shell.py` fails on any
`invoke.run(` outside `utils/shell.py`. The wrapper builds its invoke config
with `lazy=True`, so neither `/etc/invoke.yaml` nor the user's
`~/.invoke.yaml` is read: a `run.warn: true` there would otherwise turn every
failing command into a success.

A Ctrl-C stops whatever command `run` is running, and `run` raises
`KeyboardInterrupt` once the command has ended and been reaped, whatever
`warn` says (#294); invoke itself would only write `\x03` to the command's
stdin and wait on. With no terminal, the command runs in a session, and so a
process group, of its own, and the group is sent SIGINT, then SIGTERM after
`STOP_TIMEOUT` (10 s), then SIGKILL after `TERM_TIMEOUT` (2 s); a further
Ctrl-C moves on to the next signal at once. A guardian, a helper process in a
group of its own, ends the groups boxman leaves behind if boxman is killed
(SIGTERM, then SIGKILL); one that died is replaced. With a terminal, the
command stays in boxman's
group, so that it can prompt there (sudo's password) and has the terminal's
own SIGINT: it is not sent a second one, unless a signal other than the
terminal's asked for the stop, and the signals go to its shell and every
process below it, from a short-lived process in another group, as sudo
passes on none from boxman's. So never catch a `KeyboardInterrupt` without
raising it again, and no bare `except:`, `except BaseException` or
`contextlib.suppress(BaseException)` that does not either:
`tests/test_utils_shell.py` checks src for them. `run_stoppable` is `run`
with the command `exec`ed (`utils/http_download.py` runs curl with it), so
pass it a single program and its arguments. The runner sees whether its
command has ended with a `waitpid` of its own (`process_is_finished`), never
`Popen.poll()` or `Popen.wait()`: a KeyboardInterrupt can leave the lock those
take held, and `poll()` then says for good that the command is running.
`Thread.start()` waits on such a lock too, and a KeyboardInterrupt there
became `RuntimeError: release unlocked lock`, so the runner starts the
command, and the threads invoke runs beside it, inside
`_signals_held_back()`: a Ctrl-C there is handled on the way out.

`main()` runs inside `interrupt_on_signals()`, which takes a SIGTERM, SIGHUP
or SIGQUIT as a Ctrl-C (a further one moves the stop on); a signal ignored on
the way in stays ignored. A worker process that runs commands does its work
inside `interrupt_on_signals(worker=True)`, and the parent stops it with
`stop_workers()`: the SIGTERM is a Ctrl-C to the worker, which stops its
command before it exits 130, and changes nothing if the worker had the
terminal's Ctrl-C already.

The KeyboardInterrupt reaches the main thread alone. A stop that begins sets
a process-wide flag, and a runner on any other thread (a scan's reads on the
`scan_pool` threads) stops its command when it sees it, and starts no more;
code that leaves on a KeyboardInterrupt while threads of its own run
commands calls `stop_commands()`, as `InOrder` does. The main thread clears
the flag when it starts a command again. Until then it looks at the flag as
well: Python drops a KeyboardInterrupt raised while it frees an object
("Exception ignored in"), and the flag, set before that was raised, still
stops the command (`_lost_a_ctrl_c()`). The flag takes no lock, because the
signal handlers set it: a handler that runs while its own thread is inside
`threading.Event.set()` waits for that Event's lock for good. Keep whatever
a handler changes to plain values. Lifecycle hooks use
`TaskRunner.run(stoppable=True)` and the same stoppable shell runner,
preserving the up lock until cleanup ends. A program that takes over the
terminal for the user (`boxman ssh`, `exec`, `run`) runs inside
`default_stop_signals()`: a SIGTERM ends boxman at once, as before, and the
program ends on its own and puts the terminal back.

A main thread that waits on threads of its own does it as `InOrder` does
(`providers/libvirt/scan_pool.py`). It waits a slice at a time (`POLL_S`,
50 ms), never without a timeout: the kernel may hand a signal to any thread,
and Python handles it only when the main thread next runs. And it waits
inside `CtrlCsHeldBack`: a Ctrl-C there begins the stop and is counted
(`taken`), not raised, as a KeyboardInterrupt raised inside
`concurrent.futures.wait` can leave a lock held that a thread needs to end.
The code raises it itself once it holds nothing; read `taken` before the
hold begins, not inside it, or a Ctrl-C in between is counted and never
raised. The first Ctrl-C of a scan is raised from the outcome waited for,
and the way out cancels the items not started and waits for the reads under
way. A second has the commands of the reads still running killed
(`hurry_commands()`: their runners send the SIGTERM and the SIGKILL with no
grace) and waits for that, at most `LEAVE_S` (2 s); a read stuck in Python,
on a daemon thread, is left to end with boxman. On a scan's thread, each
signal of a stop also goes to the processes of the command that appear
after it, looked for every 100 ms, and a read whose command died of SIGINT
waits up to 0.2 s for the stop to begin, and then starts no other.

What the stop cannot reach: a command run through `docker exec` (the docker
runtime) goes on inside the container, as docker passes no signal on; a
command sudo runs as root gets the SIGINT and the SIGTERM, which sudo passes
on to the program it started, but not to that program's own children, and
not the SIGKILL, which only kills sudo. A job libvirtd has begun for virsh
finishes there. With a terminal, where a command shares boxman's group, a
process it starts while it is being stopped and leaves behind as it ends is
not found; without one, that process is still in the command's group, which
the stop's signals go to. And a scan's second Ctrl-C kills sudo straight
after its SIGTERM, which may be before sudo has passed that on. A program in
Python, as virt-clone and virt-install are, now and then drops a SIGINT that
comes while it is still loading, and runs on until the SIGTERM; so a test that
signals a program as it starts uses one that is not in Python (`sleep`).

`pass_env` names environment variables the wrapped command needs: the local
runtime inherits them, the docker runtime forwards each *name* with `-e`. That
is how a secret reaches a command (`sshpass -e` reads `SSHPASS`) — never put
one on an argv, where `ps` and `/proc` show it.

### A config key

- Add it to `data/templates/conf.libvirt.yml` (or `boxman.yml`) with a comment
  — that file is the canonical example users copy.
- A key whose value is a block boxman reads as a mapping (iterates with
  `.items()`, reads with `.get()`) goes into `_check_block_shapes()`
  (`manager_parts/config.py`), which runs as the config is loaded, for every
  verb: a list, a string or a number there is then one line naming its path
  (`clusters.c1.vms is a list; …`), exit 2, and `[]` or nothing under it is
  the empty block. What is inside the block is checked where it is first
  read, below. A block of `boxman.yml` goes into `checked_app_config()`,
  beside it, which `load_boxman_config()` calls; its `ssh.authorized_keys`,
  a list of strings, by `_checked_keys()`. A compose box's `build:` is
  checked there too, as the generator takes it (`_check_build()`), and so
  is its `networks:` (`_check_box_networks()`); a compose cluster's
  `networks:` names each network by a string (`_check_network_names()`)
  and gives it a mapping or nothing; a lab's `topology:`, `nodes:` and nodes by
  `validate_netlab_config()`, for the verbs that read them.
- A key that names something (a cluster, a VM or box, a template, a task,
  an ISO, a provider, a lab node, a file's path), and `project:` and a
  template's `name:`, is a string: `_check_names()`, after
  `_check_block_shapes()`, refuses one YAML reads as a number, a boolean,
  nothing or a date, naming the block and the key (`_check_name_keys()`).
  A new block whose keys are names goes there.
- Validate it where it is first read, with a message that names the key and
  what to do. Prefer failing before any disk or libvirt I/O: several validators
  (`validate_base_images()`, `validate_direct_boot_config()`,
  `validate_clone_identity_config()`, `validate_network_config()`) deliberately run up
  front — in `update` as well as `provision` — and aggregate every problem into
  one error rather than dying halfway through a parallel clone. Those are the
  verbs' prechecks (above), made before the runtime is started; the compose
  generator's checks join `provision`'s and `up`'s through
  `validate_compose_config()` (each compose session's `check_cluster()`,
  which makes the file without writing it).
- A libvirt network's value checks live in `Network` (`providers/libvirt/net.py`),
  which reads every value before it chooses its bridge (choosing one runs
  virsh). `Network.validate_config()` builds each network with
  `ask_libvirt=False` and adds the checks between networks of one project;
  `validate_network_config()` asks it through the session
  (`validate_networks()`, behind `networks`). A check that needs the host
  (a bridge another network holds) stays in `define_network()`. The session's
  network members are in `providers/libvirt/net_session.py`, a mixin
  `LibVirtSession` composes.
- A `shared_networks:` entry's key and value checks live in
  `hostnet/shared_bridges.py`: `validate()` is what `ensure()` refuses from
  the config alone, and `ensure()` reads every entry before it touches a
  bridge. An entry takes only `ENTRY_KEYS`, the bridge's and those the
  compose generator reads for a box's macvlan: a reader that starts to read
  another key adds it there. Entries that name one bridge must agree on what
  they set of it (`_all_settings()`): a key that sets the bridge goes into
  that comparison. `validate_network_config()` runs it first, for
  any project, through `validate_shared_networks()`
  (`manager_parts/netlab.py`), which also refuses the block under the docker
  runtime. What the host answers (whether the bridge is made and set as
  asked) stays in `ensure()`, as a `NetworkError` naming the entry, the
  command and what it printed (`_host_refusal()`). `plan()` says for
  `update --dry-run` what `ensure()` would do, reading only: a thing `ensure()`
  starts to do to the host needs its line there. A network on a shared bridge
  is planned then as if the bridge were up (`plan_network(bridges_to_come=)`).
- A network's name, a key of any cluster's `networks:` or of
  `shared_networks:`, is a string: `_check_network_keys()`
  (`manager_parts/config.py`) refuses one YAML reads as a number, a boolean
  or nothing (`1:`, `yes:`, `~:`) as the config is loaded, for every verb.
  It is the file's structure, and `validate_network_config()` cannot see
  it: it names a network `cluster/network`, the same for `1:` and `'1':`.
- If it affects a live resource, decide whether `update` can apply it hot,
  needs a restart, or is structural — and make the reconcile plan say which.
  One VM's plan and its application are in `providers/libvirt/vm_update.py`.

### A clone identity property

Every libvirt clone gets one offline `virt-sysprep` pass, run on the shut-off
clone right after `virt-clone`, that gives it its own machine ID, SSH host keys
and hostname. The pass runs in `providers/libvirt/clone_vm.py`; its policies,
the rename script and the plan's records (`IdentityProperty`, `IdentityPlan`,
`CloneDegradation`) are in `guest_identity.py`. Each property has a
per-VM `clone_*` policy key (`auto | required | off`, default `auto`), and
`CloneVM.build_identity_plan()` folds the enabled ones into one
`IdentityPlan`. To add a property:

1. Resolve its key in `CloneVM.__init__` with `_resolve_policy()`, and add it
   to the keys `validate_clone_identity_config()` (`manager_parts/vms.py`)
   checks before anything is created.
2. In `build_identity_plan()`, append an `IdentityProperty` plus the
   `--operations` and/or customizations it contributes (set `needs_customize`
   for the latter). Host-side inputs, such as files to upload, are produced in
   `stage_identity_plan()`.
3. Document the key in `data/templates/conf.libvirt.yml`.

Invariants to keep:

- **One pass**, not one per property — each run boots a libguestfs appliance.
- **Customizations need the `customize` operation.** Without it virt-sysprep
  exits 0 having done nothing; `assert_customize_invariant()` raises instead.
  `customize` always writes a fresh machine ID, so any customizing property
  overrides `clone_machine_id: off` (with a warning).
- **An exit 0 is not proof a customization applied.** `--hostname` writes
  `/etc/hostname` only on the distros libguestfs has a rule for (Fedora, the
  RHEL family from 7, Debian, Ubuntu); on Arch Linux it warns and does
  nothing. So the guest-side rename script writes `/etc/hostname` itself.
- **The guest-side Python runs on cloud-init's own interpreter**, as old as
  the guest: EL7's is Python 2.7 with PyYAML 3.10. Keep it to what both
  Pythons parse and to PyYAML's API before 5.1.
- **A failure resolves against the strictest enabled policy.** One `required`
  property discards the clone (`discard_unsafe_clone()`) and raises; if all are
  `auto`, a `CloneDegradation` naming every property is recorded and cloning
  continues. The pass is not atomic, so messages say the clone *may* have kept
  its template's identity.
- `provision` and `update` repeat every degradation once at the end, via
  `report_clone_degradations()` in a `finally`, so a later failure cannot hide
  it.

The pass runs only at clone time; an existing VM is never re-identified.

---

## Conventions

### Errors and exit codes

Use the hierarchy in `exceptions.py` rather than bare `Exception`:

```
BoxmanError
├── HookError              # lifecycle hook, up-lock or up-record failure
├── ConfigError            # bad conf.yml / boxman.yml, unresolvable ${env:VAR}
├── ProvisionError         # a provisioning step failed
│   ├── CloneSanitizerError    # the clone identity pass failed
│   │   ├── CloneSanitizerUnavailableError
│   │   └── CloneCleanupError
│   ├── ImageImportError
│   ├── DiskPathOccupiedError  # a new disk's path already has an entry; nothing written
│   ├── PartialInstallError    # virt-install failed after defining the domain; never retry
│   ├── DomainExistsError      # a direct-install VM's name is taken; nothing defined
│   ├── InstallRefusedError    # an ISO/PXE VM refused before anything is made for it
│   ├── SSHAccessError         # raised last; .failures holds one line per problem
│   ├── NetworkError
│   └── TemplateError
├── SnapshotError
│   └── SnapshotRecoveryError  # revert done, overlays not restored — never retry
├── RuntimeUnavailable     # docker daemon down, libvirtd unreachable — often retriable
└── CapabilityError        # a sub-command needs what no selected cluster's provider has
```

Always chain: `raise ProvisionError(...) from exc`. `main()` turns any
`BoxmanError` into a one-line `log.error` + `sys.exit(2)` with no traceback, so
the message *is* the user interface — make it say what to change. An
operation the virtualbox provider does not have yet raises its own
`BoxmanError`, `VirtualBoxNotImplementedError` (in `providers/virtualbox/`),
and so ends the same way, with a "Phase 1" note.

Do not exit 0 on a failure path. Aborts on config/restore/update were
deliberately converted from `exit 0` to raises; do not reintroduce the pattern.
Dispatch calls `getattr(manager, handler)(args)` and discards the return value,
so a verb that reports failure with `return False` exits 0 — raise instead.
Nor log the error and `sys.exit(2)` where it is met, outside `main()`: raise,
and let `main()` say it. `snapshot log` silences the log for its whole run,
and only `main()` lets an error through again, so a step of `_run`'s setup
that logged its refusal there ended in exit 2 and no word.
Provider session methods return a bool for success; check every one you call
rather than letting it drop.

### Sudo

The rules live on the libvirt command base (`providers/libvirt/commands.py`).
`_should_use_sudo_for_command()` resolves, first match wins:
`force_sudo_commands` → `rm` (never, because unlinking needs write permission
on the boxman-owned parent dir and a prompting sudo makes cleanup fail
silently) → `sudo_skip_commands` → global `use_sudo`. Matching is on the
basename of the first token. `_build()` decides the `sudo` of a tool's own
command (`virsh`, `virt-install`, `virt-clone`, `virt-sysprep`) by the same
order through `_tool_needs_sudo()`, where the tool also goes by its own name
(`_binary`). A caller that writes a tool's command itself asks
`tool_needs_sudo()`; never test `use_sudo` for it. If you add a command that
may need root, think about which bucket it belongs in rather than
blanket-wrapping it.

- `use_sudo` describes whether **virsh** needs sudo (and is the fallback for
  ordinary commands); it says nothing about whether a command needs root. A
  command that needs root wherever it runs (`iptables`, `ip link set`, sysctl
  writes) goes through `execute_shell(..., privileged=True)`, which ignores
  `use_sudo` and decides from the execution context: no prefix when already
  root — always the case under the docker runtime, which execs as root —
  `sudo` otherwise, with the force/skip lists still applied first.
- A shell string that chains commands needs a prefix per command from
  `sudo_prefix()`: `execute_shell` only looks at the first word, and a
  hand-written `sudo ` bypasses the force/skip lists entirely.

### Parallelism

The manager's parallel VM operations go through the shared `_run_parallel`
helper (`manager.py`), not raw `multiprocessing.Process` calls. It returns
`(results, failures)` keyed by task label and logs each failure; one worker's
failure must not strand the others. Carry failures to the end of the verb:
finish reconciling what did succeed, then raise one error naming what failed
(`up` is the reference).

### A VM's address

Anything that needs "the VM's address" asks `vm_ssh_address()`
(`manager_parts/networks.py`): the wait for addresses, the ssh config, the key
copy and the connection summary all do. It is the address of the VM's first
NIC on a network boxman runs DHCP on, found by MAC through
`get_vm_ip_addresses(vm, network=...)`, and for a VM with no such NIC the
first address the session reports. Do not take the first value of
`get_vm_ip_addresses(vm)` yourself: a NIC with a fixed address is up before
the management NIC's lease exists, and that address is then the only one.

A `mode: isolated` network has no host address, so the host reaches no guest
on it. A VM whose every adapter is on one (`_no_route_from_the_host()`, beside
`_hands_out_addresses()`) has no address: `vm_ssh_address()` answers None
without asking, `wait_for_vm_ips()` leaves it out of every wait,
`write_ssh_config()` writes no block, `_push_ssh_keys()` passes it over (not a
failure) and `connect_info()` says why, once. For a VM with an isolated adapter
and another, `vm_ssh_address()` passes `skip_networks=` to
`get_vm_ip_addresses()`, so an isolated NIC's address never counts; any other
VM is asked as before. A new step that waits for, keys or connects to a VM asks
the same helper.

### Destructive operations

Anything irreversible acts only on positive evidence; an observation that
fails must read as "stop", never as "nothing there".

- Gate removal on a check that fails closed: `confirm_vm_absent()` (a
  successful `virsh list` without the name), not `is_vm_defined()`, which says
  "absent" when libvirt is unreachable. For files, only `FileNotFoundError`
  from `lstat` means absent — `os.path.exists()` / `isdir()` answer False for a
  path they cannot look up.
- A VM teardown (the session's `teardown_vm()`,
  `providers/libvirt/vm_teardown.py`) removes files only through
  `remove_vm_storage()` (`providers/libvirt/disk_cleanup.py`), which admits
  them from an inventory taken before undefining and keeps anything another
  domain uses. libvirt is never asked to delete a VM's storage. A disk under
  the VM's own names that no rule admits is kept and named (rule 2c), never
  kept in silence; a retry with the saved inventory lists the boot-disk
  family again where it looks now (`_with_boot_family_now()`), for the files
  that inventory holds, so a corrected `workdir` lets rule 1 decide them.
- Extra disks boxman attaches are recorded in the domain's `<metadata>`
  (`disk_ownership.py`); detach decisions read that record, never "attached
  but not declared".
- Create disk images with `create_image_exclusive()` (`disk.py`), never a bare
  `qemu-img create`, which truncates whatever holds the path or writes through
  a symlink; an occupied path raises `DiskPathOccupiedError`.
- A recursive delete of a configured path is vetted by `_safe_delete_target()`
  (`manager_parts/flows.py`).
- A snapshot verb refuses *before* it removes anything. The manager asks every
  selected VM about a managed save (`has_managed_save()`) before the first
  snapshot is taken, and an unanswered question counts as "yes". `take` reads
  the VM's state (`_take_state()`) before `--force` clears anything, and
  `_force_clear_for_retake()` asks about the leftovers before it deletes the
  snapshot it replaces.
- A revert runs only once the overlays it can delete are backed up
  (`_preserve_snapshot_overlays()`): the target's, every newer snapshot's, and
  what the *current* snapshot records, which need not be newer than the target
  (`_overlays_the_revert_deletes()`). A backup is a hard link where one can be
  made (`_link_backups()`), else a copy, on a path taken exclusively.
  `SnapshotRecoveryError` means the revert ran: never retry it.
- **No snapshot may record an overlay of a CD-ROM.** libvirt's own
  `snapshot-delete` commits what a snapshot records into the image under it,
  which for a CD-ROM is an ISO other VMs boot from. `delete_snapshot()`
  rewrites such records first (`_unrecord_cdrom_overlays()`) and refuses when
  it cannot.
- An overlay a restore moved a CD-ROM off is *recorded* for removal
  (`providers/libvirt/pending_overlays.py`) before the drive moves, and
  removed later by the VM's next take, its teardown or `snapshot prune`: the
  scan of every domain it needs costs more than the revert. Do not put that
  scan back on the restore's path, and do not remove such a file without it.
- Reverts of VMs whose disks read one image take turns, through the `flock`
  locks of `providers/libvirt/revert_locks.py`: libvirt names the overlays by
  image and whole second, so two at once were given one file (#303). The turn
  is taken before the guest is paused.
- A snapshot list a destructive step decides from is read strictly: one virsh
  could not give is never a VM with no snapshots. `storage compact` counts
  through `count_snapshots()`, which raises for one, before anything is run on
  the VM, and refuses that VM with virsh's reason. `SnapshotManager._snapshot_tree()`
  returns None for one, naming it: a collapse, and the delete of an external
  snapshot, refuse, and the cleanup after a collapse removes nothing. The
  docker-compose `snapshot take` reads its cluster's `snapshots.json` strictly
  (`_read_snapshots(strict=True)`), before it commits and again before it
  writes the record: one it cannot read refuses the take.

### Logging

Verbosity is a level, not a boolean: default terse `STATUS` lines
(`log.status()`), `-v` info, `-vv` debug with `[time LEVEL file:func]`, `-vvv`
also echoes shell commands. `-q` is warnings and errors. `-v` is accepted
before or after the subcommand and the two are reconciled by
`resolve_verbosity()`, with a `BOXMAN_VERBOSITY` env fallback; `-q` only after
it. A message that a user must act on is a warning or error; progress
narration is info or lower; a normal state, such as a machine that has not
provisioned anything yet, is neither. What a verb was asked to show is
`status`, so a plain run prints it and `-q` hides it: a report's rows and
its empty line, a dry run's plan, the outcome (`down`'s per-VM lines,
`collapse ok`). A prompt's answer (`Aborted.`) is printed. A report never
says it found nothing in a list it could not read: that is an error naming
the cause, and the verb exits 2 once the rest is listed (`snapshot list`
reads through `list_snapshots()` and docker-compose's strict
record read). `snapshot log` reads through `list_snapshots_detailed()`,
which raises `SnapshotError`; its logger is silent, so the one line it ends
with names each VM it could not read and what virsh said. `storage df` ends
the same way, through `count_snapshots()`, its `SNAPS` cell `?`.

Everything the logger prints goes to stdout, through one handler
(`loggers/logger.py`). A `--json` mode keeps stdout for its document:
`_main()` moves that handler to stderr (`to_stderr()`) for the rest of the
command, and `main()` puts it back (`streams_kept()`); `ps --json` also
silences the log. Print the document with `print()`; never log it.

The one line saying what a command did is `status`, so a plain run prints it
and `-q` hides it: `control suspend`'s `vm <name> suspended`. The steps before
it and the detail after it are `info`. A verb that ends with another one's
work prints its own line, not both: `up` calls
`provision(closing_line=False)`.

The handler colours a level (`WARNING:`, `ERROR:`) only where it writes to a
terminal: its formatter asks `colour_wanted()` of the handler's stream for
each line, so a log `to_stderr()` moved is judged by stderr. `auto` honours
`NO_COLOR`; `list --color` sets the mode for the command (`set_color()` in
`_main()`, put back by `streams_kept()`). Colour anything else through
`colour_wanted()` too (`list` does), not `sys.stdout.isatty()` alone.

### Docs

User-visible behaviour changes need the doc updated in the same change:
`README.md` for CLI and install, `doc/network.md` for networking,
`doc/storage.md`, `doc/image-management.md`,
`doc/docker-compose-provider/` for container clusters. Do not describe a
capability more optimistically than the code delivers — several past fixes were
purely "stop overclaiming" doc corrections.

---

## Build and install

```bash
make build            # poetry build (+ wheel repackage)
make install          # build + pip install --force-reinstall dist/*.whl
make cleaninstall     # clean + install
make full-reinstall   # clean + uninstall + poetry lock + install
make clean            # remove build artifacts and __pycache__
make help             # every target with its description
```

Development mode, no install needed:

```bash
export PYTHONPATH="$PWD/src:$PYTHONPATH"
python3 src/boxman/scripts/app.py <subcommand> <args>
```

---

## Tests

Markers are declared in `pyproject.toml`:

| Marker | Meaning |
|---|---|
| `unit` | fast, no external systems |
| `smoke` | CLI-level (argparse, `--help`, config dry-run) |
| `regression` | guards for fixes already landed |
| `slow` | >5s; excluded from a default run |
| `integration` | needs Docker with compose v2 and `/dev/kvm`; excluded from a default run |

`addopts = "-m 'not slow and not integration'"`, so a bare `pytest` runs the
fast tiers only. Shared fixtures are in `tests/conftest.py`.

### Running them safely

The integration tier creates docker networks, libvirt domains and image
downloads. Run every tier inside the **disposable test-runner VM** rather than
on your workstation:

```bash
make test-vm-up                      # provision the VM (one-time; slow, downloads a template), then check it
make test-vm-up rebuild=1            # the same, rebuilding the VM's base template first
make test-vm-check                   # does the VM have what the integration tier needs?
make test-vm-sync                    # rsync the repo in and (re)install the venv
make test-vm-test                    # default selection (all but slow/integration)
make test-vm-test tier=integration   # the Docker + nested-KVM tier
make test-vm-test pytest_args="-k test_name"
make test-vm-destroy                 # tear it down
```

`data/dev/test-runner/README.md` lists what the VM carries (docker,
containerlab for the hybrid lab boxes, oras for the `oci://` box) and the
nested-KVM requirement.

The VM is cloned from a base template that `make test-vm-up` reuses however
old it is, and `make test-vm-destroy` keeps. `make test-vm-up` ends with
`make test-vm-check`, which fails when the VM lacks a tool the integration
tier needs (containerlab or oras at the pinned version, `virt-sysprep`,
`docker`), when its disk is smaller than the config gives it, or when it has
no `/dev/kvm`. A missing tool or a small disk means the template predates
`data/dev/test-runner/conf.yml`: run `make test-vm-destroy`, then
`make test-vm-up rebuild=1`. Do the same after changing a version that
config pins, or its `disk_size`.

Host-side targets exist for quick local iteration but are not CI-grade:

```bash
make test                                  # all default-selected tests
make test verbose=1                        # -v
make test pytest="tests/test_runtime.py"   # one file
make test pytest_args="-k test_name"       # one test
make test-integration                      # docker-compose runtime integration tests
make test-provision                        # box provisioning integration tests
make test-dc-e2e                           # docker-compose *provider* e2e tests
make check-box-images                      # probe every box's image/ISO URLs
```

`check-box-images` needs network but downloads nothing and touches no libvirt,
so it is safe on the host; run it when a box's `image.uri` or `isos:` changes.

`make test-vm-up`, `make test-vm-test tier=integration` and the
`test-provision` target are all **long operations** — minutes, with downloads.
Never fire one off silently; ask, or run it in the background and say so.

### Writing tests

- Give a `smoke`, `integration` or `slow` test its marker. A test that names
  none of those tiers is marked `unit` when it is collected
  (`tests/conftest.py`), so the tiering only works if a test that is not a
  unit test says so. `regression` goes with any tier.
- Mock the shell boundary, not the logic. The libvirt provider is tested by
  asserting on the composed `virsh` / `virt-install` command strings and on
  parsed output fixtures; go through the same helpers rather than inventing a
  new mocking style.
- `tests/conftest.py` has the shared pieces: `make_bare_manager()` builds a
  `BoxmanManager` without loading config files, for unit-testing mixin
  methods; `project_context()` makes what a session or a `Network` is told of
  its project, for a test with no manager to ask; and every test outside the integration tier gets an empty `HOME`
  of its own (with `XDG_CONFIG_HOME` inside it), set before any of its
  fixtures is set up, and a per-user cache dir of its own. No such test may
  read or write the real `~/.config/boxman`, neither `boxman.yml` nor the
  cache, nor anything else under the developer's home: a test that needs a
  file there writes it into its own `HOME` first, and a class- or
  module-scoped fixture keeps its files under `tmp_path_factory`. An
  `integration` test keeps the `HOME` it was started with. Patch
  `boxman.config_cache.DEFAULT_CACHE_DIR` if one needs a specific cache dir.
- A test double more than one file uses lives in `tests/fakes/`, imported by
  bare name (`from fakes.libvirt_host import FakeHost`); `tests/README.md`
  lists them.
- A session double is `session_double(provider_type)` from
  `tests/fakes/sessions.py`, never a bare `MagicMock()`. It is made from the
  provider's session class: a member the class does not have, or a call its
  method would not take, fails the test as it would fail boxman, where a bare
  mock answers it. Its config surface (`provider_config`, `uri`, `use_sudo`)
  is real. A test whose manager holds two providers' sessions takes a double
  of each; assert that a session was asked nothing with
  `double.mock_calls == []`, not with `assert_not_called()` on a member its
  class may not have. A member whose body only asks the session itself
  (`RUN_ON_THE_DOUBLE`: libvirt's `update_vm`, `teardown_vm`, `collapse_vm`,
  `compact_vm`, `vm_disk_paths`, `ensure_memory_snapshot_dir`,
  `ensure_disk_snapshot_dir`, `prune_plan`, `prune_apply`, `pools_on_trees`,
  `retire_pools`, `pool_target_status`, `pool_stale` and `pool_not_prunable`)
  runs on the double: answer the members it asks, and read back what it
  asked.
- A test that runs a command asks for the `fake_shell` fixture. It gives each
  command its answer by the words of its argv
  (`fake_shell.on("virsh", "domstate", stdout="running\n")`) and reads back
  what ran (`fake_shell.ran("virt-install").command`). A command the test gave
  no answer for fails it, and so does one its answer refuses with an
  `AssertionError`, even where the code under test catches the exception;
  any other exception an answer raises is what running the command raised.
  Do not patch a module's own name for the shell
  function (`direct_vm._shell_run`, `import_image.run`): that test breaks when
  the name is renamed or merged. Many older files still do; move one over when
  you change it. `tests/README.md` has the details.
- Where the code depends on what libvirt *does* (a revert, a delete, a media
  change), use a double that does the same rather than asserting on a command
  a real libvirt would answer differently: `_RevertingLibvirt` and `_Libvirt`
  in `tests/test_libvirt_snapshot.py`, `_Domain` in
  `tests/test_take_when_not_running.py`, and `FakeDomain` in
  `tests/fakes/libvirt_cdrom_domain.py`. Extend the double when you rely on
  another libvirt behaviour, and say in its docstring where you measured it.
- Regression tests for a landed fix get the `regression` marker and a comment
  naming what broke.
- Integration tests must clean up after themselves; a test that leaves a
  libvirt domain or docker network behind will poison later runs.

---

## CI

`.github/workflows/ci.yml` runs on push and PR against `main`/`polish`, on
Python 3.10 and 3.12:

```
ruff check src tests scripts
python -m pytest tests
```

So the gate is **lint clean plus the default (fast) test selection**. Docker
and KVM steps are deliberately absent — the integration tier is excluded by
design and must not be wired into CI.

Ruff config: `target-version = py310`, `line-length = 100`, rules
`E,F,W,I,N,UP,B` with `E501` ignored. Tests additionally waive `N802/N803/N806`
and `E501`. mypy is configured lenient by default with strict overrides for the
newer clean modules (`boxman.exceptions`, `boxman.utils.decorators`) — extend
that list rather than loosening it when you add a clean module.

Run the gate locally before pushing:

```bash
ruff check src tests scripts
python -m pytest tests
```

---

## Working notes

- **`data/dev/` is development scaffolding**, not a reference for new example
  configs. `boxes/` holds the user-facing examples; `data/templates/` holds the
  canonical schema templates.
- **`.boxman/` directories are generated runtime state.** `make dev-clean`
  removes them (with a prompt); `make boxes-clean` handles root-owned leftovers
  under `boxes/`.
- **Generated artifacts are not source.** `conf.rendered.yml`, a cluster's
  `docker-compose.yml`, `ssh_config` and `inventory/01-hosts.yml` are rewritten
  from config; fix the generator, never the output. `conf.rendered.yml` holds
  every `env()` value resolved, so it is created 0600 — keep it that way.
- **Teardown removes only folders boxman owns.** `_remove_files()` (what
  `deprovision --cleanup` and `destroy` remove generated files with) removes a
  folder only if it is empty and strictly inside the root it was given,
  resolved (`os.path.commonpath`, no symlink followed out). A generated file
  elsewhere goes, its folders stay: nothing records which folders boxman made.
- **`workspace.path` and each cluster `workdir` are spelled once, at load**
  (`_settle_workdir_spellings()`, first in `resolve_workspace_defaults()`),
  by `workspace_file_path(path, None)`: `~` expanded, absolute against the
  cwd, `..` folded as written, not through a symlink. That is the rule of
  the named keys below, so every root `workspace_file_path()` and
  `files_key_path()` resolve under is already absolute; do not respell a
  root, and do not add a third rule. The spellings as written that differ
  are kept (`_workdirs_as_written`): what a boxman before #294 left where the
  kernel resolved them (`_split_files()`, `_split_workdirs()`) is copied by
  `adopt_files_left_by_split()`, which `_run` calls for a row with
  `uses_workspace_files` after the capability check, never at load, only
  into a directory with a `.boxman-runtime` marker; it is named at teardown
  (`_name_files_left_by_split()`), and its memory images are looked for by
  the VM teardown and `snapshot prune`.
- **A `files:` key's path is `files_key_path()`'s** (`utils/env_loader.py`): the key
  joined to its root as written, then `~` expanded. `write_files()`,
  `_remove_files()` and every check ask it; do not join a key to its root
  again. `validate_files_keys()`, in `provision`'s and `update`'s checks and
  at the start of `up`, refuses a key the user wrote that starts with `~` or `$` or leads out
  of its root. Boxman's own keys, absolute when `workspace:` says so, are
  exempt by the key itself, and `_holds()` gives an override spelled
  otherwise the generated key's spelling. A named key (`env_file`,
  `inventory`, `ansible_config`, a cluster's `ssh_config` and
  `admin_key_name`) goes by `workspace_file_path()` instead, `~` expanded
  first, wherever it is written, read or removed.
- **The env file and the ansible config are kept once they exist**, by key:
  `write_files(keep=)` is given their `workspace.files` keys
  (`_generated_keys()`), whatever the file names. A stale kept env file
  shadows config changes; `provision` names the variables in it that differ
  from what it would write (read as text, never sourced), and `up` on an
  existing project writes only the files that are missing
  (`write_missing_files()`). A file of the user's belongs in
  `workspace.extra_env_files`, which `load_workspace_env()` sources after the
  env file and nothing writes or removes: `destroy`'s in-use scan keeps one in
  the workspace. Keep it that way.
- **The projects cache is runtime-scoped and written atomically**, and it
  tolerates a corrupt file rather than crashing. Keep both properties if you
  touch `config_cache.py`. A missing file is an empty cache, with no warning:
  every machine starts without one. After `read_projects_cache()`,
  `cache.projects` is a dict, the missing file's case included.
- **`make loc` (runs cloc in docker) / `make loc-detailed` (plain Python)**
  report lines of code by category if you need to size a change.

### libvirt behaviour the snapshot code is built on

Measured on libvirt 10.10. The `qemuSnapshot…` names are libvirt's functions,
for reading its source.

- A memory snapshot of a shut-off domain is refused ("memory state cannot be
  saved with offline or disk-only snapshot"), so it is taken `--disk-only`. A
  domain holding a managed save takes a disk-only snapshot all the same, and
  its next start then restores the saved memory against the disks as they were
  before it, writing into the snapshot's backing files. Hence the refusal.
- A revert to an external snapshot builds a new qcow2 overlay on *every* disk
  with media, CD-ROMs included, whatever `snapshot='no'` says
  (`qemuSnapshotRevertExternalPrepare`). It is `<source stem>.<epoch>`, beside
  the source the snapshot's saved definition names, and never in a
  `disk_snapshot_dir`.
- The revert deletes the overlays the *current* snapshot records: its
  `<revertDisks>` when it has any, else its `<disks>`. It records the new ones
  in the snapshot reverted to, under `<revertDisks>` when that has children,
  else as its `<disks>` (`qemuSnapshotRevertExternalFinish`).
- Deleting the current snapshot makes its parent current, and
  `snapshot-list` sorts by name. So never infer which snapshot is current, or
  newer, from an order: read `snapshot-current` and the tree.
- A domain a revert started from a memory image does not know its CD-ROM has a
  tray, and a live media change fails with "Tray of device '…' is not open"
  until the tray is opened through QMP (`CDROMManager.move_tray()`).
- `virsh change-media` replaces the `<source>` alone and keeps the driver
  type, which puts a raw ISO behind `type='qcow2'` on a drive a revert left on
  an overlay. `change_media()` sends the whole element with `update-device`.

---

## Review checklist for a change

- Does it hook into `up`, not only `provision`?
- Does it go through the runtime wrapper for anything that shells out, with
  any secret passed via `pass_env` rather than on the argv?
- Does a command that needs root use `privileged=True`, not `use_sudo`?
- Does it use `_select_vm_targets()` for `--vms` / `--cluster`?
- Does it take a VM's address from `vm_ssh_address()`, not from the first
  value of `get_vm_ip_addresses()`, and leave out a VM the host has no route to
  (`_no_route_from_the_host()`)?
- Does it raise a typed `BoxmanError` with an actionable message, chained from
  the original — never `return False` from a verb or drop a provider bool?
- Does every delete or overwrite go through the fail-closed gates under
  "Destructive operations"?
- Does it validate up front and aggregate errors, rather than failing halfway
  through a parallel operation?
- Are new config keys in `data/templates/` with a comment?
- Is the user-facing doc updated in the same change, and does it avoid claiming
  more than the code does?
- Is there a test at the right tier, with the right marker?
- Does `ruff check src tests scripts` pass, and the default pytest selection?


### Lifecycle hook changes

`manager_parts/hooks.py` wraps only `up`; without named hooks it calls the
old body directly. `hooks:` is checked by `validate_hooks_config()`, one of
`up_checks()`, so a bad one is refused before the runtime is started; `up()`
makes those checks before the first hook for a caller that is not the CLI.
With `post_up` hooks it also asks `_refuse_a_whole_project_run()`
(`misc.py`), the rule of `run` and `ssh` over several clusters. Keep Talos logic in its box. Hook launch/env and lock/record
I/O errors become `HookError`, preserving the phase and whether resources
are already up. Do not catch a stop without re-raising it. The CLI may prepare
the Docker runtime before the manager runs a pre-hook; hooks run on the host.
The stoppable hook path supplies stdin EOF through `/dev/null`; task pipes
and redirections can still supply input. `BOXMAN_UP_PENDING_RECORD` is only
for pre-hooks; post-hooks use the current `BOXMAN_UP_RECORD`.

The pending receipt is private, atomic and scoped to the config and effective
runtime/libvirt URI. It is acknowledged only after all post-hooks succeed.
Carry UUIDs only when both inventories match; record network creation before
an isolation failure can replace its outcome. The inventory is the sessions'
to read: `unit_uuids()` behind `units`, `network_uuids()` behind `networks`.
No inventory or storage error is evidence of absence. The post-up inventory is
retried once after two seconds; a second failure is a `HookError` that says
the infrastructure is up and what the next up cannot tell its hooks, never
adoption by name.

`tests/test_up_hooks.py` covers the real CLI error boundary, signal cleanup,
context precedence, receipt recovery and the libvirt session's inventory
through `fake_shell`. The Talos driver tests run real hooks with fake
provisioning and tool boundaries; four contract cases stay default, the
remaining matrix is `slow` and has a path-selected CI job.
