"""
Task runner for executing named tasks defined in boxman conf.yml.

Tasks are shell commands defined in the ``tasks`` section of a project's
conf.yml.  They run with environment variables loaded from the workspace
env file, giving them access to variables like INVENTORY, SSH_CONFIG,
GATEWAYHOST, etc.

Security note
-------------
``subprocess.run(..., shell=True)`` is used intentionally: task commands
come from the project owner's own ``conf.yml`` and routinely include
pipelines, redirects, and command substitution that require a shell.
The trust boundary is "whoever wrote conf.yml can run anything they
like" — the same privilege level as running shell scripts by hand.

As defense in depth, VM / cluster names flowing into shell commands go
through :func:`_validate_safe_name` so externally-derived identifiers
(e.g. from a CI variable) can't sneak shell metacharacters into an
``ssh`` invocation.

Task commands may contain ``{{ placeholder }}`` markers that are filled
from CLI flags at invocation time.  Placeholder names use underscores;
the corresponding CLI flags use hyphens::

    # conf.yml
    tasks:
      cmd:
        description: "run a shell command on all hosts"
        command: ansible all {{ flags }} -m ansible.builtin.shell {{ more_flags }} -a

    # CLI
    boxman run cmd --flags "--limit node01" --more-flags "--become" -- curl ifconfig.me

    # resolves to:
    # ansible all --limit node01 -m ansible.builtin.shell --become -a 'curl ifconfig.me'

By default, tokens after ``--`` are appended as separate arguments.  For
tasks where they should be joined into a single shell-quoted argument
(e.g. ansible ad-hoc ``-a``), set ``extra_args_mode: quoted``::

    tasks:
      cmd:
        description: "run a shell command on all hosts"
        command: ansible all -m ansible.builtin.shell -a
        extra_args_mode: quoted    # joins extra args into one quoted string

      site:
        description: "run the site playbook"
        command: ansible-playbook site.yml
        # extra_args_mode: append  (default — keeps tokens separate)

Placeholders that are not provided on the CLI are removed (replaced with
the empty string).  The ``{{ name }}`` syntax is converted to ``{name}``
before Jinja2 rendering so it does not conflict with Jinja2 expressions
like ``{{ env("VAR") }}``.

Example conf.yml::

    workspace:
      env_file: ~/workspaces/myinfra/env.sh

    tasks:
      ping:
        description: "Ping all hosts via ansible"
        command: ansible all {{ flags }} -m ansible.builtin.ping

      site:
        description: "Run ansible site playbook"
        command: ansible-playbook {{ flags }} --become ansible/site.yml {{ tags }}

Usage::

    boxman run ping
    boxman run ping --flags "--limit node01"
    boxman run site --flags "--limit head01" --tags "--tags slurm"
"""

import os
import re
import shlex
import stat
import subprocess
from typing import Any

from boxman import log
from boxman.exceptions import ConfigError
from boxman.utils.env_loader import load_workspace_env
from boxman.utils.shell import default_stop_signals, run

#: Names (VMs, clusters, hosts) that will be interpolated into a shell
#: command must match this pattern. Alphanumerics, underscore, hyphen,
#: dot — nothing that a shell treats specially. Rejects backticks,
#: semicolons, ``$(…)``, whitespace, quotes, etc.
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_safe_name(name: str, kind: str = "name") -> None:
    """
    Raise :class:`ValueError` when *name* is empty or contains characters
    that could be interpreted by a shell.

    Used at the boundary where user-supplied identifiers (typically VM
    or cluster names) get interpolated into shell commands under
    ``subprocess.run(..., shell=True)``.
    """
    if not name or not SAFE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"unsafe {kind} {name!r}: must match {SAFE_NAME_RE.pattern}"
        )


class TaskRunner:
    """
    Resolves and executes tasks from a boxman project configuration.

    Args:
        config: The full project configuration (parsed conf.yml).
        cluster_name: Optional cluster name to scope the workspace env to.
            If not given, the whole project: a project of one cluster is
            that cluster, and with several none is layered (the manager
            refuses a run it cannot serve, ``_refuse_a_whole_project_run``).
    """

    def __init__(
        self,
        config: dict[str, Any],
        cluster_name: str | None = None,
    ):
        self.config = config
        self.tasks: dict[str, dict[str, Any]] = config.get("tasks", {})
        self.workspace_config: dict[str, Any] = config.get("workspace", {})

        # Resolve cluster for env loading
        clusters = config.get("clusters", {})
        if cluster_name:
            if cluster_name not in clusters:
                raise ConfigError(f"cluster '{cluster_name}' not found in config")
            self.cluster_name = cluster_name
        else:
            self.cluster_name = next(iter(clusters)) if len(clusters) == 1 else None

        self.cluster_config = (
            clusters.get(self.cluster_name, {}) if self.cluster_name else {}
        )

        #: the ssh_config a run over the whole project falls back to when its
        #: env file names none (the manager's _refuse_a_whole_project_run)
        self.ssh_config_fallback: str | None = None

        # Lazily loaded
        self._env: dict[str, str] | None = None

    @property
    def env(self) -> dict[str, str]:
        """
        Return the merged environment for task execution.

        Combines the current process environment with variables sourced
        from the workspace env file.  Cached after first access.
        """
        if self._env is None:
            self._workspace_vars = load_workspace_env(
                self.cluster_config, self.workspace_config,
                ssh_config_fallback=self.ssh_config_fallback,
            )
            self._env = os.environ.copy()
            self._env.update(self._workspace_vars)

            # Also set INFRA to the project name if not already set
            if "INFRA" not in self._env and "project" in self.config:
                self._env["INFRA"] = self.config["project"]
                self._workspace_vars["INFRA"] = self.config["project"]

        return self._env

    def list_tasks(self) -> list[dict[str, str]]:
        """
        Return a list of task summaries.

        Returns:
            A list of dicts with ``name`` and ``description`` keys.
        """
        result = []
        for name, task in self.tasks.items():
            result.append({
                "name": name,
                "description": task.get("description", ""),
            })
        return result

    def _log_env(self) -> None:
        """Log workspace environment variables at info level."""
        # Access self.env to ensure _workspace_vars is populated
        _ = self.env
        for key in sorted(self._workspace_vars):
            log.info(f"  {key}")

    @staticmethod
    def extract_placeholders(command: str) -> list[str]:
        """Return placeholder names found in *command*.

        Placeholders use the ``{name}`` syntax (single curly braces).
        """
        return re.findall(r"(?<!\$)\{(\w+)\}", command)

    def run(
        self,
        task_name: str,
        extra_args: list[str] | None = None,
        task_flags: dict[str, str] | None = None,
        *,
        extra_env: dict[str, str] | None = None,
        cwd: str | None = None,
        workspace_env: bool = True,
        stoppable: bool = False,
    ) -> int:
        """
        Execute a named task.

        Args:
            task_name: The task key from the ``tasks`` section.
            extra_args: Additional arguments appended to the command.
            task_flags: Values for ``{placeholder}`` markers in the command.
            extra_env: Variables set for this run on top of the task
                environment (``boxman up`` hooks pass ``BOXMAN_HOOK`` etc.).
            cwd: The directory to run in when the task sets no ``workdir``
                of its own; None keeps the usual workspace default.
            workspace_env: False runs with the process environment only,
                without sourcing the workspace env file (a ``pre_up`` hook
                runs before the workspace exists).
            stoppable: Stop a lifecycle hook with boxman and wait for cleanup;
                ordinary foreground tasks keep their existing signal behaviour.

        Returns:
            The exit code of the task process.

        Raises:
            ConfigError: If the task is not defined.
        """
        if task_name not in self.tasks:
            available = ", ".join(self.tasks.keys()) if self.tasks else "(none)"
            raise ConfigError(
                f"task '{task_name}' not found. Available tasks: {available}"
            )

        task = self.tasks[task_name]
        command = task["command"].strip()

        # Substitute {placeholder} markers with values from task_flags.
        # Whitespace adjacent to a removed placeholder collapses to a single
        # space; spacing anywhere else — e.g. inside quoted arguments of a
        # flag value — is preserved as written.
        def _replace(match):
            lead, name, trail = match.groups()
            if task_flags and task_flags.get(name):
                return f"{lead}{task_flags[name]}{trail}"
            return " " if lead and trail else ""

        command = re.sub(r"( ?)(?<!\$)\{(\w+)\}( ?)", _replace, command).strip()

        # Append extra arguments (everything after -- on the CLI).
        # "quoted" mode joins them into a single shell-quoted argument
        # (useful for ansible -a); default "append" keeps them as separate tokens.
        if extra_args:
            mode = task.get("extra_args_mode", "append")
            if mode == "quoted":
                command = command + " " + shlex.quote(" ".join(extra_args))
            else:
                command = command + " " + " ".join(extra_args)

        # Resolve workdir: task-level > the caller's cwd > workspace.workdir
        # > workspace.path > cluster workdir > cwd
        if "workdir" in task and (task["workdir"] or cwd is None):
            workdir = task["workdir"]
        elif cwd is not None:
            workdir = cwd
        else:
            workdir = self.workspace_config.get(
                "workdir",
                self.workspace_config.get(
                    "path",
                    self.cluster_config.get("workdir", None),
                ),
            )
        if workdir:
            workdir = os.path.expanduser(workdir)

        log.info(f"running task '{task_name}'")
        if workspace_env:
            self._log_env()
            env = self.env
        else:
            env = os.environ.copy()
        if extra_env:
            env = {**env, **extra_env}
        log.info(f"workdir: {workdir or os.getcwd()}")
        log.info(f"command: {command}")

        if stoppable:
            if workdir:
                if not stat.S_ISDIR(os.stat(workdir).st_mode):
                    raise NotADirectoryError(workdir)
                command = f"cd {shlex.quote(workdir)} && {command}"
            # invoke disables its stdin pump for noninteractive commands,
            # but leaves the child pipe open. Give hooks EOF instead of a
            # pipe that an accidental read would wait on forever. Explicit
            # task pipelines/redirections still supply their own input.
            command = f"exec </dev/null; {command}"
            return run(command, shell="/bin/sh", env=env, replace_env=True,
                       warn=True, hide=False, echo=False).exited

        with default_stop_signals():
            result = subprocess.run(
                command,
                shell=True,
                env=env,
                cwd=workdir,
            )

        return result.returncode

    def run_command(
        self,
        command: str,
        extra_args: list[str] | None = None,
        ansible_flags: str | None = None,
    ) -> int:
        """
        Execute an ad-hoc command with the workspace environment loaded.

        The command is wrapped with ``ansible all -m ansible.builtin.shell``
        so it runs on all inventory hosts.

        Args:
            command: The shell command to run.
            extra_args: Additional arguments appended to the command.
            ansible_flags: Extra flags passed to the ansible command
                (e.g. ``--limit cluster_1_node01``).

        Returns:
            The exit code of the process.
        """
        if extra_args:
            command = command + " " + " ".join(extra_args)

        ansible_cmd = (
            "ansible all -m ansible.builtin.shell -a " + shlex.quote(command)
        )
        if ansible_flags:
            ansible_cmd = ansible_cmd + " " + ansible_flags

        command = ansible_cmd

        workdir = self.workspace_config.get(
            "workdir",
            self.workspace_config.get(
                "path",
                self.cluster_config.get("workdir", None),
            ),
        )
        if workdir:
            workdir = os.path.expanduser(workdir)

        log.info("running ad-hoc command")
        self._log_env()
        log.info(f"workdir: {workdir or os.getcwd()}")
        log.info(f"command: {ansible_cmd}")

        with default_stop_signals():
            result = subprocess.run(
                command,
                shell=True,
                env=self.env,
                cwd=workdir,
            )

        return result.returncode

    def ssh_to_host(self, vm_name: str | None = None) -> int:
        """
        Open an interactive SSH session to a VM.

        Uses SSH_CONFIG and GATEWAYHOST from the workspace environment.
        Defaults to the gateway host when *vm_name* is not given.

        Args:
            vm_name: The VM to connect to.  If ``None``, uses GATEWAYHOST.

        Returns:
            The exit code of the ssh process.

        Raises:
            ConfigError: No VM was named and the workspace environment has
                no GATEWAYHOST (as before the first ``up``), or the name
                could not be a host's.
        """
        host = vm_name or self.env.get("GATEWAYHOST", "")
        if not host:
            raise ConfigError(
                "no VM name given and GATEWAYHOST is not set in the workspace "
                "environment: name a VM (`boxman ssh <vm>`), or run "
                "`boxman up` first, which writes the workspace's env.sh"
            )
        # Kept although no shell sees the name any more (below): a name
        # with shell metacharacters in it is no host's, whoever passed it
        # (CI variables, automation).
        try:
            _validate_safe_name(host, kind="vm/host name")
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

        # An argv list, not a shell string: SSH_CONFIG is under the
        # workspace, and a blank in that path split the -F argument (#223).
        ssh_config = self.env.get("SSH_CONFIG", "")
        command = (["ssh", "-F", ssh_config, "-t", host] if ssh_config
                   else ["ssh", "-t", host])

        workdir = self.workspace_config.get(
            "workdir",
            self.workspace_config.get(
                "path",
                self.cluster_config.get("workdir", None),
            ),
        )
        if workdir:
            workdir = os.path.expanduser(workdir)

        log.info(f"ssh to '{host}'")
        self._log_env()
        log.info(f"workdir: {workdir or os.getcwd()}")
        log.info(f"command: {shlex.join(command)}")

        with default_stop_signals():
            result = subprocess.run(
                command,
                env=self.env,
                cwd=workdir,
            )

        return result.returncode
