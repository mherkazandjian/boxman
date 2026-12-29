# `hooks:` — tasks before and after `boxman up`

A project can name existing tasks as lifecycle hooks:

```yaml
tasks:
  check:
    command: ./scripts/check-host.sh
  configure:
    command: ./scripts/configure.sh
hooks:
  pre_up: [check]
  post_up: [configure]
```

Only `boxman up` runs hooks. `provision`, `update` and other verbs do not.
With no hooks, or empty phase lists, `up` takes no hook lock, reads no hook
inventory and writes no hook record. Its ordinary provisioning behaviour
is unchanged.

## Schema and order

`hooks` is a mapping with only `pre_up` and `post_up`. Each value is a list
of task names, or `null`. Every named task must have a nonempty string
`command`; its optional `workdir` must be a string or `null`.

`up` refuses what is wrong with the config before it starts a runtime or
runs a hook, in one line and exit 2: an invalid `hooks:`, and everything else
it can tell from the config alone, such as a cluster with no `workdir` or a
`files:` key that leads out of its root. With several clusters, `post_up`
hooks follow the rule of a `boxman run` with no `--cluster`: the project needs
a `workspace.path`, and its VM clusters must write one `ssh_config` between
them. What only a *first* up needs, such as a VM's `base_image`, is checked
after the `pre_up` hooks: only libvirt can tell whether the VMs are there.
(Under a Docker runtime never started there are none, so it is checked with
the rest.)

An up then goes through these steps:

1. Take a nonblocking, per-project lock in the user's boxman cache.
2. Run `pre_up` tasks in order, before provisioning or starting project
   resources. These tasks cannot depend on a newly generated workspace.
3. If there are `post_up` tasks, read the UUIDs of the project's libvirt VMs
   and networks, those the config names.
4. Run the normal `up`: provision, start, resume or reconcile an already
   running project.
5. Read the UUIDs again and save the creation receipt and up record.
6. Run `post_up` tasks in order, then acknowledge the receipt when all succeed.

**Docker runtime:** CLI runtime preparation precedes these steps. It may
create workdirs and start or recreate the libvirt container even if a
`pre_up` hook later fails. Hooks always run on the **host**, as shell tasks;
a hook's bare `virsh` does not address the container's libvirt automatically.
Use `BOXMAN_RUNTIME` to reject a runtime your hook cannot support.

The lock is `~/.config/boxman/cache/locks/up-<project>.lock`. It serializes hooked ups by the same user,
not separate users or other tools. A second hooked up fails immediately
with `another boxman up of project ... is running`. A hook must not invoke
another hooked up of its own project.

## Failures and interruption

A hook's nonzero exit, missing workdir, or missing/broken workspace env file
becomes one `HookError` and CLI exit **2**. The error names the phase and task;
later hooks do not run. Lock and record filesystem errors are also reported
without a traceback. After a post-hook failure, infrastructure remains up;
fix the cause and run `boxman up` again. Hooks must be safe to repeat,
including a hook that succeeded before a later hook failed.

A failure or Ctrl-C in the up body runs no post-hook. If the project has
`post_up` hooks, boxman tries to write a `failed` record containing the
observed resources, without hiding the original error if recording also fails. This is best effort: an unavailable
inventory, unwritable storage, a second interruption or SIGKILL can prevent
it. A stale record must never be treated as the current run's.

Hooks use boxman's stoppable command runner. Ctrl-C, or SIGTERM, SIGHUP or
SIGQUIT to boxman under its CLI signal handlers, stops the hook before
releasing the lock: SIGINT, up to 10 seconds for cleanup, then SIGTERM, then SIGKILL after
2 more seconds. Later hooks do not run and boxman ends as an interrupted
command (130). SIGKILL cannot run boxman cleanup; the lock disappears with
the process and the command guardian only provides best-effort cleanup.
A hook that launches detached work must manage that work itself. There is
**no execution timeout** for a hook that is not interrupted;
put a timeout in the task command if needed. Ordinary `boxman run` keeps its
foreground-program signal behaviour.

## Environment and working directory

A hook uses its nonempty task `workdir`, otherwise conf.yml's directory.
An explicit relative `workdir` is relative to boxman's starting directory.
An empty string or `null` counts as unset. `pre_up` uses the process
environment; `post_up` adds the workspace environment as `boxman run` does,
with the project's one `ssh_config` as `SSH_CONFIG` when the env file names
none. With `-v`, boxman logs the names of the workspace variables, not their
values.
Hooks receive EOF on stdin (`/dev/null`). Commands needing input must supply
their own pipe or redirection. A command that opens the terminal itself
(`/dev/tty`, as `sudo` and `ssh` do to ask for a password) still reaches it,
and waits there for an answer.

The following values override inherited and workspace values:

| Variable | Value |
| --- | --- |
| `BOXMAN_HOOK` | `pre_up` or `post_up` |
| `BOXMAN_CONF_DIR` | Absolute directory containing this config |
| `BOXMAN_CONF_FILE` | Absolute config filename |
| `BOXMAN_PROJECT` | Rendered project name |
| `BOXMAN_RUNTIME` | Effective runtime name (`local` or `docker-compose`) |
| `BOXMAN_UP_RUN_ID` | Unique ID of this invocation |
| `BOXMAN_UP_FORCE` | `1` for `--force`, otherwise `0` |
| `BOXMAN_UP_RECORD` | Absolute current record path for post-hooks; empty for pre-hooks |
| `BOXMAN_UP_PENDING_RECORD` | Pre-hooks only: prior unconsumed receipt, if any; empty for post-hooks |

Shell `$NAME` and `${NAME}` both work. Task `{name}` placeholders still apply;
hooks supply no CLI task flags, so an unset placeholder is removed. Boxman
renders conf.yml from the process environment; it does not source a box's
private `inputs.env`. Export the inputs before invoking boxman, or use the
box's documented wrapper.

## The up record and retry receipts

Both exist only for `post_up` hooks: an up with `pre_up` hooks alone reads no
inventory and records nothing.

Before post-hooks, boxman writes `<workspace.path>/boxman-up-record.json`
atomically, mode 0600. A relative workspace is resolved against boxman's
starting directory. Without `workspace.path`, the record is beside conf.yml;
ignore it in version control. The containing directory must exist after up.

```json
{
  "boxman_up_record": 1,
  "project": "myproject",
  "run_id": "4f0c...",
  "status": "succeeded",
  "force": false,
  "finished_at": "2026-12-17T13:29:32Z",
  "created": {"domains": {"<domain>": "<uuid>"}, "networks": {}},
  "carried": {"domains": {}, "networks": {}},
  "present": {"domains": {"<domain>": "<uuid>"}, "networks": {}}
}
```

- `created` contains resources attributed to this up's provisioning, plus
  networks its reconciliation created, recreated or partially created, and
  still-matching UUID receipts from an unfinished earlier post-up phase.
  Resources that merely appear during a start/resume/reconcile are not owned.
- `carried` identifies the subset handed over from an earlier unfinished
  post-up phase. Both the before and after inventories must still match its
  UUID. A replacement under an old name is never carried forward.
  For generic hooks, carried entries can also come from a failed up body's
  observed creations; a carried UUID alone does not certify that the
  creating run succeeded. Talos requires a successful pending handoff.
- `present` contains the declared project resources found after up.
- `status` describes the up body: `succeeded` or `failed`, not hook success.

A private pending receipt is saved in the cache before writing the workspace
record. It is scoped to the config path, project and libvirt/runtime context,
contains `post_up_pending: true`, and is removed only after all post-hooks
succeed. A pre-hook can inspect `BOXMAN_UP_PENDING_RECORD` read-only to allow
recovery before its own ownership file was saved. It must check the project,
status, full expected topology and every UUID; names alone are not proof.
After a successful post-up phase, the next unchanged up has empty `created`.
If an intervening retry's up body fails without changing those claims, the
earlier receipt remains valid; the workspace record separately reports the
failed invocation. If the cache cannot save a receipt at all, boxman reports
that ownership needs inspection rather than promising automatic recovery.

A receipt that cannot be read, or is not one (`cannot read pending up record`,
`invalid pending up record`), stops every hooked up of the project before its
hooks. The error names the file. Removing it is safe for the VMs and networks;
the next up then cannot tell its hooks that an earlier one created them.

Check the current record's project and `run_id == BOXMAN_UP_RUN_ID` before
using it. Every inventory query checks its exit status. A failed after-up
inventory is retried once after two seconds while the lock is held, so one
transient failure does not discard the creation receipt. If both reads fail,
boxman stops with `cannot read what boxman up created: …; the infrastructure
is up; the post_up hooks did not run`. The VMs and networks stay as they are.
The next up runs the `post_up` hooks, but its `created` does not hold what this
one made: boxman does not invent UUIDs, nor adopt resources later by name. A
hook that must know what is its own has to be told by hand, or the project
destroyed and brought up again.

## `--force`

Hooks do not change `--force`. With a partial project or a stale cache
registration, `up --force` deprovisions and reprovisions. A complete project
is started, resumed or reconciled, never recreated merely because of this
flag. A fresh project is provisioned either way. Hooks receive the flag and
may refuse it.

The [Talos box](../boxes/talos-unattended/README.md) rejects force and nonlocal
runtimes. Its pre-hook checks capacity and ownership; its post-hook saves a
pending UUID claim before live verification, then configures the cluster.
