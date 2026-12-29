"""Inspection and ad-hoc execution handlers (ps, show-conf, run-task, ...) for BoxmanManager."""

import json
import os
import sys
from typing import Any

import yaml

from boxman.exceptions import BoxmanError, ConfigError
from boxman.loggers.logger import colour_wanted
from boxman.task_runner import TaskRunner
from boxman.utils.hostnames import ssh_alias


class MiscMixin:

    def list_projects(self, cli_args) -> None:
        """
        List all registered projects.

        The listing is what ``list`` is asked to show, so a plain run logs
        it at ``status``: it is printed by default, once at ``-v``, and
        ``-q`` hides it. It is laid out as ``--pretty`` lays it out.
        ``--pretty`` prints it whatever the level. Either is in colour
        only on a terminal (``--color auto``, the default), always with
        ``--color yes`` and never with ``--color no``. ``--json`` prints
        the document alone, never in colour.
        """
        projects = self.cache.list_projects()

        pretty = getattr(cli_args, 'pretty', None) if cli_args else None
        use_json = getattr(cli_args, 'json', False) if cli_args else False
        color = getattr(cli_args, 'color', 'auto') if cli_args else 'auto'

        # --- JSON output ---
        if use_json:
            print(json.dumps(projects if projects else {}, indent=2, default=str))
            return

        if pretty:
            show = print
        else:
            show = self.logger.status
            pretty = 'plain'
        # escape codes are for a terminal: a pipe or a file gets them only
        # when asked for, and NO_COLOR turns them off; the logger's rule
        use_color = colour_wanted(sys.stdout, color)
        for line in self._project_listing(projects, pretty, use_color):
            show(line)

    @staticmethod
    def _project_listing(projects: dict, pretty: str, use_color: bool) -> list[str]:
        """
        The lines of ``list``'s listing of *projects*, laid out as *pretty*
        says (``plain`` or ``table``), with ANSI colours when *use_color*.
        """
        lines: list[str] = []
        out = lines.append

        # ANSI helpers
        if use_color:
            bold = "\033[1m"
            cyan = "\033[1;36m"
            green = "\033[1;32m"
            yellow = "\033[1;33m"
            dim = "\033[2m"
            reset = "\033[0m"
        else:
            bold = cyan = green = yellow = dim = reset = ""

        if not projects:
            out(f"{yellow}No projects registered.{reset}")
            return lines

        if pretty == 'table':
            # Collect rows: [project, config, runtime, networks_summary]
            rows = []
            for proj_name, proj_info in projects.items():
                if isinstance(proj_info, dict):
                    conf = proj_info.get('conf', 'n/a')
                    runtime = proj_info.get('runtime', 'n/a')
                    networks = proj_info.get('networks', {})
                    net_parts = []
                    for net_name, net_info in networks.items():
                        if isinstance(net_info, dict):
                            ip = net_info.get('ip_address', 'n/a')
                            bridge = net_info.get('bridge_name', 'n/a')
                            net_parts.append(f"{net_name} (ip={ip}, br={bridge})")
                        else:
                            net_parts.append(net_name)
                    nets_str = "; ".join(net_parts) if net_parts else "-"
                else:
                    conf = str(proj_info)
                    runtime = "n/a"
                    nets_str = "-"
                rows.append((proj_name, conf, runtime, nets_str))

            headers = ("PROJECT", "CONFIG", "RUNTIME", "NETWORKS")
            # compute column widths
            col_widths = [len(h) for h in headers]
            for row in rows:
                for i, cell in enumerate(row):
                    col_widths[i] = max(col_widths[i], len(cell))

            def fmt_row(cells, header=False):
                parts = []
                for i, cell in enumerate(cells):
                    parts.append(cell.ljust(col_widths[i]))
                line = "  ".join(parts)
                if header:
                    return f"{bold}{line}{reset}"
                return line

            out("")
            out(fmt_row(headers, header=True))
            out("  ".join("-" * w for w in col_widths))
            for row in rows:
                out(fmt_row(row))
            out("")

        else:
            out("")
            out(f"{bold}Registered projects:{reset}")
            out("")
            for proj_name, proj_info in projects.items():
                out(f"  {cyan}{proj_name}{reset}")
                if isinstance(proj_info, dict):
                    conf = proj_info.get('conf', 'n/a')
                    runtime = proj_info.get('runtime', 'n/a')
                    out(f"    {dim}config:{reset}  {conf}")
                    out(f"    {dim}runtime:{reset} {runtime}")

                    networks = proj_info.get('networks', {})
                    if networks:
                        out(f"    {dim}networks:{reset}")
                        for net_name, net_info in networks.items():
                            ip = net_info.get('ip_address', 'n/a') if isinstance(net_info, dict) else 'n/a'
                            bridge = net_info.get('bridge_name', 'n/a') if isinstance(net_info, dict) else 'n/a'
                            out(f"      {green}-{reset} {net_name}")
                            out(f"          {dim}ip:{reset} {ip}  {dim}bridge:{reset} {bridge}")
                else:
                    out(f"    {proj_info}")
                out("")
        return lines

    ### end control vm functions ####
    ### task runner functions ####
    def _refuse_a_whole_project_run(self, cluster: str | None,
                                    hooks: bool = False) -> str | None:
        """
        A ``run`` or ``ssh`` with no cluster covers the whole project (the
        combined inventory, the workspace's ssh_config); with several
        clusters it is refused when that cannot reach every host: there is
        no ``workspace.path`` (so no inventory of the whole project), or the
        VM clusters write more than one ssh_config file. The ``post_up``
        hooks of an ``up`` are such a run (*hooks*): ``up`` takes no
        ``--cluster``, so the refusal says what to set instead.

        Returns:
            The whole project's one ssh_config file, absolute, for a run of
            several clusters to fall back to when its env file names none;
            None for one cluster, a cluster named, or no VM cluster.

        Raises:
            ConfigError: naming why, and the way out.
        """
        if cluster or len(self.config.get('clusters') or {}) < 2:
            return None
        if not (self.config.get('workspace') or {}).get('path'):
            raise ConfigError(
                "the project has no workspace.path, so there is no inventory "
                "of the whole project: " + (
                    "set it for the hooks.post_up tasks to run with" if hooks
                    else "name a cluster with --cluster"))
        groups = self._ssh_config_groups()
        if len(groups) > 1:
            files = "; ".join(f"{', '.join(c for c, _, _ in group)}: {path}"
                              for path, group in groups.items())
            raise ConfigError(
                f"the project's clusters write {len(groups)} ssh_config files "
                f"({files}), so a run over the whole project cannot reach "
                f"every host: " + (
                    "give them one for the hooks.post_up tasks to run with"
                    if hooks else "name one with --cluster"))
        return os.path.abspath(next(iter(groups))) if groups else None

    def _cluster_of_ssh_name(self, name: str) -> str | None:
        """The cluster of the VM ``ssh`` reaches as *name*, its alias or its
        ``node<N>``, or None."""
        nodes = self._node_aliases()
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                if name in (ssh_alias(cluster_name, vm_name, vm_info or {}),
                            nodes.get((cluster_name, vm_name))):
                    return cluster_name
        return None

    def run_task(self, cli_args):
        """
        Run a named task or ad-hoc command with the workspace environment.
        """
        runner = TaskRunner(
            config=self.config,
            cluster_name=getattr(cli_args, "cluster", None),
        )

        if getattr(cli_args, "list_tasks", False):
            tasks = runner.list_tasks()
            if not tasks:
                print("No tasks defined in conf.yml")
                return
            max_name = max(len(t["name"]) for t in tasks)
            for task in tasks:
                desc = task["description"]
                print(f"  {task['name']:<{max_name}}  {desc}")
            return

        runner.ssh_config_fallback = self._refuse_a_whole_project_run(
            runner.cluster_name)
        extra_args = getattr(cli_args, "extra_args", None) or []

        if getattr(cli_args, "cmd", None):
            exit_code = runner.run_command(
                cli_args.cmd,
                extra_args,
                ansible_flags=getattr(cli_args, "ansible_flags", None),
            )
        else:
            task_name = cli_args.task_name
            remaining = getattr(cli_args, "remaining_args", [])

            # Parse dynamic task flags from remaining CLI args based on
            # {placeholder} markers in the task command.
            task_flags = {}
            if task_name and task_name in runner.tasks:
                task_cmd = runner.tasks[task_name].get("command", "")
                placeholders = TaskRunner.extract_placeholders(task_cmd)

                if placeholders and remaining:
                    placeholder_set = set(placeholders)
                    # Python's argparse._parse_optional() returns None (positional)
                    # for argument strings that contain a space, so a flag value
                    # like '--limit node01' (a single bash-quoted arg) lands in
                    # extra_args instead of remaining.  We detect this by checking
                    # whether the next element in remaining is itself a recognised
                    # placeholder flag; if so, the current flag's value was
                    # consumed by argparse and is at the front of extra_args.
                    extra_args = list(extra_args)  # mutable copy; pops are visible at runner.run()
                    i = 0
                    while i < len(remaining):
                        arg = remaining[i]
                        if not arg.startswith("--"):
                            raise ConfigError(
                                f"unrecognized argument: {arg}")

                        name = arg[2:].replace("-", "_")
                        if name not in placeholder_set:
                            raise ConfigError(
                                f"unrecognized argument: {arg}")

                        # Determine the value for this flag.  Normal case:
                        # remaining[i + 1] is the value.  Exception: if that
                        # next arg is itself a recognised placeholder flag, the
                        # value for this flag was misclassified as a positional
                        # by argparse and sits at the front of extra_args.
                        value = None
                        if i + 1 < len(remaining):
                            next_arg = remaining[i + 1]
                            if next_arg.startswith("--"):
                                next_name = next_arg[2:].replace("-", "_")
                                if next_name not in placeholder_set:
                                    # next_arg is a value that starts with --
                                    value = next_arg
                                    i += 2
                                # else: next_arg is another flag → fall through
                            else:
                                value = next_arg
                                i += 2

                        if value is None:
                            # Value not in remaining; consume from extra_args.
                            if not extra_args:
                                raise ConfigError(
                                    f"argument {arg}: expected a value")
                            value = extra_args.pop(0)
                            i += 1

                        task_flags[name] = value
                elif remaining:
                    raise ConfigError(
                        f"unrecognized arguments: {' '.join(remaining)}. "
                        f"Task '{task_name}' has no {{placeholder}} markers "
                        f"in its command.")

            exit_code = runner.run(task_name, extra_args, task_flags=task_flags)

        if exit_code != 0:
            import sys
            sys.exit(exit_code)

    def _get_vm_list(self) -> list[tuple[str, str, str]]:
        """
        Return the ordered list of VMs from the config.

        Returns:
            List of (cluster_name, vm_name, full_virsh_name) tuples.
            The list index is the boxman VM id (0-based).
        """
        project = self.config.get("project", "")
        prj_prefix = f"bprj__{project}__bprj_"
        vms = []
        for cluster_name, cluster in self.config.get("clusters", {}).items():
            for vm_name in cluster.get("vms", {}).keys():
                full_name = f"{prj_prefix}{cluster_name}_{vm_name}"
                vms.append((cluster_name, vm_name, full_name))
        return vms

    def _sessions_of_vms(self, vm_list) -> list[tuple[Any, list[str]]]:
        """
        Each session of the clusters of *vm_list* (:meth:`_get_vm_list`'s
        rows) that reads its VMs' states, once, with the full names of its
        VMs, for a verb that only looks (:meth:`_viewer_session`).
        """
        groups: list[tuple[Any, list[str]]] = []
        for cluster_name, _vm_name, full_name in vm_list:
            if not self.cluster_can(cluster_name, 'units'):
                continue
            session = self._viewer_session(cluster_name)
            for known, names in groups:
                if known is session:
                    names.append(full_name)
                    break
            else:
                groups.append((session, [full_name]))
        return groups

    def resolve_vm_name(self, identifier: str) -> str:
        """
        Resolve a VM identifier to the name ``boxman ssh`` hands to ssh: the
        VM's ``ssh_config`` alias, ``{cluster}_{hostname}`` (#247).

        The identifier can be:
        - A numeric boxman id (from ``boxman ps``)
        - A VM name (returned as-is)

        Raises:
            ConfigError: If the numeric id is out of range, or the project
                has no VM for it to be one of.
        """
        if identifier.isdigit():
            vm_list = self._get_vm_list()
            idx = int(identifier)
            if not vm_list:
                # its range would read (0--1)
                raise ConfigError(f"VM id {idx}: this project has no VMs")
            if idx < 0 or idx >= len(vm_list):
                raise ConfigError(
                    f"VM id {idx} out of range (0-{len(vm_list) - 1})"
                )
            cluster_name, vm_name, _ = vm_list[idx]
            vm_info = self.config["clusters"][cluster_name]["vms"][vm_name] or {}
            return ssh_alias(cluster_name, vm_name, vm_info)
        return identifier

    def show_conf(self, cli_args, merged_provider=None):
        """
        Display the effective merged configuration.

        Shows the merged provider config and the rendered project config.
        With ``--json``, outputs a single JSON object.
        """
        as_json = getattr(cli_args, 'json', False)

        # The text load_config() rendered, when this manager did the load.
        # The on-disk dump is not read back: it is best-effort and is absent
        # on a read-only config dir (#164 CL-C1), and the in-memory copy is
        # the one that was actually parsed.
        rendered_config = getattr(self, 'rendered_config_text', None)

        if as_json:
            output = {
                "provider": merged_provider or {},
                "rendered_config": yaml.safe_load(rendered_config) if rendered_config else None,
            }
            print(json.dumps(output, indent=2, default=str))
            return

        # Plain text output
        print("Provider config")
        print("───────────────")
        if merged_provider:
            for key, value in merged_provider.items():
                print(f"  {key}: {value}")
        else:
            print("  (none)")

        print()
        print("Rendered config")
        print("───────────────")
        if rendered_config:
            print(rendered_config)
        else:
            print("  (no rendered config available — run 'boxman provision' first)")

    def ps(self, cli_args):
        """
        Display the state of all project VMs in a table.

        With ``-p``, two extra columns are added showing the provider-specific
        virsh Id and virsh Name for each VM.
        """
        provider_info = getattr(cli_args, 'provider_info', False)
        as_json = getattr(cli_args, 'json', False)

        vm_list = self._get_vm_list()
        dc_clusters = self._compose_clusters

        if not vm_list and not dc_clusters:
            if as_json:
                print(json.dumps([], indent=2))
            else:
                print("No VMs or containers defined in configuration")
            return

        # The VMs' Ids and states, from each session that reads them (its
        # provider has ``units``), once per session. A VM no session lists,
        # or whose session cannot be asked, is "not created".
        vm_info: dict[str, tuple[str, str]] = {}
        for session, names in self._sessions_of_vms(vm_list):
            try:
                vm_info.update(session.unit_states(names))
            except BoxmanError:
                continue

        # Build records: libvirt VMs first (numeric ids), then dc containers.
        records = []
        for idx, (cluster_name, vm_name, full_name) in enumerate(vm_list):
            virsh_id, state = vm_info.get(full_name, ("-", "not created"))
            rec = {"id": idx, "cluster": cluster_name, "vm": vm_name,
                   "provider": self.provider_type_for_cluster(cluster_name),
                   "state": state}
            if provider_info:
                rec["virsh_id"] = virsh_id
                rec["virsh_name"] = full_name
            records.append(rec)

        for cluster_name, cluster in dc_clusters.items():
            try:
                status = {
                    r["service"]: r for r in
                    self._dc_session(cluster_name).container_status(
                        cluster_name, cluster)
                }
            except Exception as exc:  # a status probe must never break `ps`
                self.logger.warning(
                    f"could not query containers for '{cluster_name}': {exc}")
                status = {}
            for box_name in (cluster.get("boxes") or {}):
                row = status.get(box_name)
                state = "not created"
                if row:
                    state = row["state"] + (
                        f" ({row['health']})" if row.get("health") else "")
                rec = {"id": "-", "cluster": cluster_name, "vm": box_name,
                       "provider": "docker-compose", "state": state}
                if provider_info:
                    rec["virsh_id"] = "-"
                    rec["virsh_name"] = "-"
                records.append(rec)

        if as_json:
            print(json.dumps(records, indent=2))
            return

        if not records:
            print("No VMs or containers defined in configuration")
            return

        # Print table
        if provider_info:
            headers = ("Id", "Cluster", "Name", "Provider", "State",
                       "Virsh Id", "Virsh Name")
            rows = [(str(r["id"]), r["cluster"], r["vm"], r["provider"],
                     r["state"], r["virsh_id"], r["virsh_name"]) for r in records]
        else:
            headers = ("Id", "Cluster", "Name", "Provider", "State")
            rows = [(str(r["id"]), r["cluster"], r["vm"], r["provider"],
                     r["state"]) for r in records]

        col_count = len(headers)
        widths = [
            max(len(headers[i]), *(len(row[i]) for row in rows))
            for i in range(col_count)
        ]
        print("  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=False)))
        print("  ".join("-" * w for w in widths))
        for row in rows:
            print("  ".join(val.ljust(w) for val, w in zip(row, widths, strict=False)))

    def ssh_session(self, cli_args):
        """
        Open an interactive SSH session to a VM.
        """
        vm_name = getattr(cli_args, "vm_name", None)
        cluster = getattr(cli_args, "cluster", None)

        # Resolve numeric id to VM name; a VM named is reached through its
        # own cluster's ssh_config, whatever the project's shape
        if vm_name:
            vm_name = self.resolve_vm_name(vm_name)
            cluster = cluster or self._cluster_of_ssh_name(vm_name)

        runner = TaskRunner(config=self.config, cluster_name=cluster)
        runner.ssh_config_fallback = self._refuse_a_whole_project_run(
            runner.cluster_name)

        exit_code = runner.ssh_to_host(vm_name)

        if exit_code != 0:
            import sys
            sys.exit(exit_code)

    def _resolve_container_target(self, target: str) -> tuple[str, str]:
        """Resolve a ``boxman exec`` target to ``(cluster, box)``.

        ``<cluster>.<box>`` is split on the last dot; a bare ``<box>`` is
        allowed when exactly one docker-compose cluster defines it. Raises
        ``ConfigError`` for an unknown target or one that names a libvirt VM
        (which should use ``boxman ssh``).
        """
        dc_clusters = self._compose_clusters
        if '.' in target:
            cluster, box = target.rsplit('.', 1)
            if cluster not in (self.config.get('clusters') or {}):
                raise ConfigError(f"no cluster '{cluster}' in this project.")
            if not self._is_compose_cluster(cluster):
                raise ConfigError(
                    f"cluster '{cluster}' is a libvirt cluster — use "
                    f"'boxman ssh' for VMs, not 'boxman exec'."
                )
            return cluster, box
        matches = [
            cn for cn, cl in dc_clusters.items()
            if target in (cl.get('boxes') or {})
        ]
        if len(matches) == 1:
            return matches[0], target
        if not matches:
            raise ConfigError(
                f"no docker-compose container '{target}' — give the target as "
                f"'<cluster>.<box>' (dc clusters: "
                f"{', '.join(dc_clusters) or 'none'})."
            )
        raise ConfigError(
            f"container '{target}' is ambiguous across clusters "
            f"{', '.join(matches)} — use '<cluster>.<box>'."
        )

    def exec_container(self, cli_args):
        """Exec into a docker-compose container via ``docker compose exec``.

        Interactive shell when no command is given (``--shell`` picks the shell);
        a trailing command (after ``--`` when it has flags) runs
        non-interactively. Runs the argv list with ``shell=False`` and inherited
        stdio, so an interactive shell attaches to the real terminal.
        """
        import subprocess
        import sys

        from boxman.utils.shell import default_stop_signals

        cmd = list(getattr(cli_args, 'cmd', None) or [])
        shell = getattr(cli_args, 'shell', None) or 'sh'

        cluster, box = self._resolve_container_target(cli_args.target)
        cluster_cfg = self.config['clusters'][cluster]
        argv = self._dc_session(cluster).exec_command_for(
            cluster, cluster_cfg, box, cmd=cmd or None, shell=shell
        )
        self.logger.info(f"exec: {' '.join(argv)}")
        # attached to the terminal: a SIGTERM to boxman leaves it to end on
        # its own, as it did (#294 review)
        with default_stop_signals():
            result = subprocess.run(argv)
        if result.returncode != 0:
            sys.exit(result.returncode)
