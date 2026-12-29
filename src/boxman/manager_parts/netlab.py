"""Netlab/containerlab lifecycle for BoxmanManager."""

import json
import os
from pathlib import Path

from boxman.exceptions import ConfigError
from boxman.hostnet import shared_bridges
from boxman.manager_parts.config import _block, _not_a_mapping
from boxman.runtime import canonical_runtime_name


class NetlabMixin:

    ### end register the project in the cache
    ### networks define / remove / destroy
    def validate_shared_networks(self) -> None:
        """
        Check top-level ``shared_networks:`` from the config alone, running
        nothing: refused under the docker runtime, then each entry's values
        (:func:`boxman.hostnet.shared_bridges.validate`).
        :meth:`validate_network_config` runs it with the other config-only
        checks, and :meth:`ensure_shared_bridges` first. Found there alone,
        a refusal on a first ``up`` came once the project was registered and
        its templates built.

        Raises:
            ConfigError: naming the runtime, or the entry and its value.
        """
        shared = (self.config or {}).get('shared_networks')
        if not shared:
            return

        # The bridges are created in the *host* network namespace, but under
        # the docker runtime the guests live in the container's. A bridge
        # made here would be invisible to them, and boxman would report
        # creating it and then fail to use it in the same run (#164 FBN-12).
        #
        # Refusing is deliberate. Creating them where the VMs actually live
        # is a feature, not a bug fix, and the failure it replaces is not
        # even consistently visible: a `mode: bridge` libvirt network is
        # checked in-runtime by Network.validate_runtime_prerequisites(),
        # but an adapter naming a shared network directly becomes
        # source_type='bridge' (naming.py) and is attached with
        # `attach-device`, which never reaches that check at all.
        if canonical_runtime_name(self.runtime) == 'docker-compose':
            raise ConfigError(
                f"shared_networks is not supported with the docker runtime: "
                f"the {len(shared)} declared bridge(s) would be created on "
                f"the host, while the VMs run in the runtime container's "
                f"network namespace and cannot see them. Use "
                f"`--runtime local`, or drop the shared_networks block.")
        shared_bridges.validate(shared)

    def ensure_shared_bridges(self) -> None:
        """Create host Linux bridges declared under top-level ``shared_networks:``.

        Idempotent and cross-project safe. No-op when ``shared_networks`` is
        absent. Bridges are intentionally *not* removed on destroy — multiple
        boxman projects can share the same bridge.
        """
        shared = (self.config or {}).get('shared_networks')
        if not shared:
            return
        self.validate_shared_networks()

        self.logger.info(f"ensuring {len(shared)} shared bridge(s) exist on host")
        # Deliberately no privilege argument. Host bridge commands need
        # CAP_NET_ADMIN no matter what the libvirt provider's `use_sudo` says
        # about virsh -- the two settings share a word and mean different
        # things, and forwarding that flag here (#164 FBN-12) left every
        # project with `use_sudo: false` unable to bring its bridges up at
        # all. shared_bridges decides from the process's own euid.
        shared_bridges.ensure(shared)

    def plan_shared_bridges(self) -> None:
        """Say what :meth:`ensure_shared_bridges` would do to the host, and
        do none of it: ``update --dry-run``."""
        shared = (self.config or {}).get('shared_networks')
        if not shared:
            return
        self.validate_shared_networks()
        shared_bridges.plan(shared)

    def _shared_bridge_names(self) -> set[str]:
        """The host bridges :meth:`ensure_shared_bridges` makes and brings
        up."""
        shared = (self.config or {}).get('shared_networks') or {}
        return {entry['bridge'] for entry in shared.values()}

    def deploy_netlab(self) -> None:
        """Render and deploy the containerlab topology, if configured.

        No-op when there's no ``containerlab:`` block or ``enabled: false``.
        Runs preflight first so a missing ``containerlab`` / ``docker`` binary
        surfaces a clear error before any shell-out is attempted.
        """
        netlab = self.netlab
        if netlab is None:
            return
        netlab.preflight()
        # Resolve startup-config templates relative to the *config file's*
        # directory. abspath() is required: run the documented way
        # (`cd boxes/<box> && boxman up`), config_path is the bare relative
        # default "conf.yml", so os.path.dirname() would return "" — which
        # render_topology treats as "unset" and falls back to the workspace
        # dir, where configs/ does not exist (FileNotFoundError on sw1's
        # startup-config).
        source_root = (os.path.dirname(os.path.abspath(self.config_path))
                       if self.config_path else None)
        netlab.render_topology(source_root=source_root)
        netlab.deploy()

    def destroy_netlab(self) -> None:
        """Tear down the containerlab lab, if configured.

        Ordered before libvirt/network teardown in ``deprovision`` so lab
        container veths release their hold on shared bridges first.
        """
        netlab = self.netlab
        if netlab is None:
            return
        try:
            # a block naming no lab is no lab to destroy either
            self.validate_netlab_config(templates=False)
            netlab.preflight()
        except Exception as exc:
            # Binary missing post-hoc is survivable — we still want to tear
            # down libvirt state even if containerlab is no longer on PATH.
            self.logger.warning(f"skipping containerlab destroy: {exc}")
            return
        netlab.destroy()

    def ensure_netlab_up(self) -> None:
        """Idempotent reconciliation of the containerlab lab state.

        Called from ``boxman up`` so `down`/`up` cycles (or a host reboot)
        bring the lab back alongside the VMs. Deploys fresh if absent,
        starts stopped nodes if some containers linger, no-ops if already
        running.
        """
        netlab = self.netlab
        if netlab is None:
            return
        netlab.preflight()
        # Render the topology so ensure_up has a .clab.yml to deploy from
        # if the lab is missing entirely. abspath() so a bare relative
        # --conf (the default "conf.yml") resolves to the box directory
        # rather than "" — see deploy_netlab() for the full rationale.
        source_root = (os.path.dirname(os.path.abspath(self.config_path))
                       if self.config_path else None)
        netlab.render_topology(source_root=source_root)
        netlab.ensure_up()

    ### end task runner functions ####
    ### netlab (containerlab) CLI handlers ####
    #
    # Each of them ends in a ConfigError -- one line and exit 2 -- when the
    # project has no lab to act on, rather than log the reason and exit 0.
    def validate_netlab_config(self, templates: bool = True) -> None:
        """
        Refuse a ``containerlab:`` block no lab can be made from, before
        anything is: one without ``lab_name``, and, with *templates* (for a
        verb that renders the topology), a topology the lab cannot read
        (:meth:`_lab_nodes`) or a ``startup-config: *.j2`` that is not
        there, resolved as :meth:`deploy_netlab` resolves it. A project
        with no enabled block has nothing to check.

        Raises:
            ConfigError: naming the key, and the node of each template.
        """
        # read as the ``netlab`` property reads it: no lab is built to say
        # that a project has none
        lab_config = (self.config or {}).get("containerlab")
        if not lab_config or not lab_config.get("enabled", True):
            return
        lab = self.netlab
        if not lab.lab_config.get("lab_name"):
            raise ConfigError("containerlab.lab_name is required")
        if not templates:
            return
        root = (Path(os.path.dirname(os.path.abspath(self.config_path)))
                if self.config_path else lab.workdir)
        nodes = self._lab_nodes(lab.lab_config)
        missing = []
        for node, info in nodes.items():
            startup = str(info.get("startup-config") or "")
            if startup.endswith(".j2") and not (root / startup).resolve().exists():
                missing.append(
                    f"containerlab.topology.nodes.{node}.startup-config: "
                    f"template not found: {(root / startup).resolve()}")
        if missing:
            raise ConfigError("; ".join(missing))

    @staticmethod
    def _lab_nodes(lab_config: dict) -> dict:
        """
        ``containerlab.topology.nodes``, as the lab reads them to render the
        topology and to look a node up: the topology and its nodes are
        mappings, and one with nothing under it, or ``[]``, has no node;
        each node is a mapping. ``links:`` and what is inside a node are
        containerlab's to check.

        Raises:
            ConfigError: naming the block by its path, for a topology, its
                nodes or a node that is something else, or a node with
                nothing under it. They ended up, provision, ``netlab
                deploy`` and ``netlab ssh`` in an ``AttributeError`` or
                ``TypeError`` traceback.
        """
        topology = lab_config.get("topology")
        if topology is None or topology == []:
            return {}
        if not isinstance(topology, dict):
            raise _not_a_mapping("containerlab.topology", topology)
        nodes = topology.get("nodes")
        if nodes is None or nodes == []:
            return {}
        if not isinstance(nodes, dict):
            raise _not_a_mapping("containerlab.topology.nodes", nodes)
        for node in nodes:
            _block(nodes, node, f"containerlab.topology.nodes.{node}", 'refused')
        return nodes

    def _lab(self, templates: bool = False):
        """The project's lab, for a ``boxman netlab`` verb to act on;
        :meth:`validate_netlab_config` has checked its block, and its
        startup-config templates with *templates*.

        Raises:
            ConfigError: The config has no ``containerlab:`` block, or it
                says ``enabled: false``, or the block names no lab or a
                template that is not there.
        """
        if self.netlab is None:
            raise ConfigError(
                "no 'containerlab:' block in conf.yml (or enabled: false)")
        self.validate_netlab_config(templates=templates)
        return self.netlab

    def netlab_deploy(self, cli_args):
        """``boxman netlab deploy`` — render topology and deploy the lab."""
        self._lab(templates=True)
        self.deploy_netlab()

    def netlab_destroy(self, cli_args):
        """``boxman netlab destroy`` — destroy only the containerlab lab.

        Unlike ``destroy``, which goes on with its own teardown when
        containerlab is gone, or fails, a missing tool or a failed destroy
        ends it: the lab is what was asked for.
        """
        lab = self._lab()
        lab.preflight()
        lab.destroy(check=True)

    def netlab_inspect(self, cli_args):
        """``boxman netlab inspect`` — print lab state as JSON."""
        lab = self._lab()
        lab.preflight()
        print(json.dumps(lab.inspect(), indent=2))

    def netlab_ssh(self, cli_args):
        """``boxman netlab ssh <node>`` — print ssh command for a lab node."""
        print(self.netlab_ssh_command(cli_args))

    def netlab_checks(self, cli_args=None) -> None:
        """
        What ``netlab destroy`` and ``netlab inspect`` refuse from the
        config alone (:meth:`_lab`): no lab to act on, or one with no name.
        The CLI makes the check before it starts the runtime
        (``Verb.precheck``); the verb makes it again.
        """
        self._lab()

    def netlab_deploy_checks(self, cli_args=None) -> None:
        """
        What ``netlab deploy`` refuses from the config alone: as
        :meth:`netlab_checks`, and a ``startup-config`` template that is not
        there (:meth:`_lab` with its templates).
        """
        self._lab(templates=True)

    def netlab_ssh_command(self, cli_args) -> str:
        """
        The command ``netlab ssh`` prints: the lab's block and the
        arguments alone decide it. The lab's containers are containerlab's,
        on this host whatever the runtime, and are reached by their names
        (``clab-<lab>-<node>``), so the verb needs only the project
        (``Needs.PROJECT``): no app config, no runtime, no session. Under
        ``Needs.SESSIONS`` it started the docker runtime, made the workdirs
        and wrote a default boxman.yml, only to print this.

        Raises:
            ConfigError: no lab to act on (:meth:`_lab`), or no node of it
                named.
        """
        lab = self._lab()
        # the node is looked up in the topology
        self._lab_nodes(lab.lab_config)
        node_name = getattr(cli_args, "node", None)
        if not node_name:
            raise ConfigError("missing required argument: node name")
        user = getattr(cli_args, "user", None)
        try:
            return lab.ssh_command(node_name, user=user)
        except KeyError as exc:
            # the lab's own message: the node is not one of its nodes
            raise ConfigError(exc.args[0]) from exc
