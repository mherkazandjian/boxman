"""
The network members of the libvirt session (:class:`NetworkSessionMixin`):
a network defined, planned against what libvirt has, changed live, started
and removed, and a domain put back on one that was recreated.
"""

import os
import tempfile
import time
from collections.abc import Collection
from typing import Any
from xml.etree import ElementTree as ET

from boxman import log
from boxman.exceptions import ConfigError, NetworkError

from . import net_reconcile
from .commands import VirshCommand
from .destroy_vm import shutdown_and_wait
from .net import Network
from .virsh_parse import parse_domiflist


class NetworkSessionMixin:

    def define_network(self,
                       name: str = None,
                       info: dict[str, Any] | None = None,
                       workdir: str | None = None) -> bool:
        """
        Define a network that can be used to be attached to the interfaces of vms.

        Args:
            name: Name of the network
            info: Dictionary containing network configuration
            workdir: Working directory for XML files (resolved to absolute
                     path so it works inside container runtimes)

        Returns:
            True if successful, False otherwise
        """
        # Resolve workdir to an absolute path so it is valid both on the
        # host and inside a bind-mounted docker-compose container.
        if workdir:
            workdir = os.path.abspath(os.path.expanduser(workdir))
            os.makedirs(workdir, exist_ok=True)

        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            project_context=self.project_context)

        status = network.define_network(file_path=os.path.join(workdir, f'{name}_net_define.xml'))

        return status

    def validate_networks(self, networks: dict[str, Any]) -> None:
        """
        Check networks from their config alone, before anything is made
        (:meth:`Network.validate_config`).

        Args:
            networks: each network's block, by the name its problems are
                reported under (``cluster/network``)

        Raises:
            ConfigError: naming every problem, in one line.
        """
        Network.validate_config(networks)

    def reattach_domain_network(self,
                                domain: str,
                                network_name: str) -> str:
        """
        Reconnect a domain's interfaces after its network was recreated.

        Destroying a libvirt network deletes the bridge and libvirt does not
        put the guests back when it returns -- the domain keeps running with a
        tap that is attached to nothing. Two ways back:

        - hot: detach and re-attach the interface. Free when it works, but it
          needs pci hotplug support in the guest's machine type and an
          operating system that answers the unplug request. It fails outright
          with ``Bus 'pci.0' does not support hotplugging`` on machine types
          without it.
        - cold: power-cycle the domain. Always works, because the persistent
          domain XML still names the network, so the interface is rebuilt from
          scratch on boot.

        Hot is tried first and cold is the fallback.

        Args:
            domain: the domain name
            network_name: the fully qualified network name

        Returns:
            ``hot``, ``cold``, ``skipped`` (not running, or not attached) or
            ``failed``.
        """
        virsh = VirshCommand(provider_config=self.provider_config)

        iflist = virsh.execute("domiflist", domain, hide=True, warn=True)
        if not iflist.ok:
            return 'failed'

        interfaces = []
        for row in parse_domiflist(iflist.stdout):
            if row.type == 'network' and row.source == network_name:
                interfaces.append({'model': row.model, 'mac': row.mac})

        if not interfaces:
            return 'skipped'

        state = virsh.execute("domstate", domain, hide=True, warn=True)
        if not state.ok:
            return 'failed'
        state_text = state.stdout.strip()

        if 'shut off' in state_text:
            # a stopped domain rebuilds its interfaces from the persistent
            # config the next time it starts, so there is nothing to repair
            return 'skipped'

        if 'paused' in state_text or 'pmsuspended' in state_text:
            # the qemu process outlived the bridge, so the tap is dead just as
            # it is for a running guest -- resuming does not rebuild it. Wake
            # the guest so it can answer the shutdown request, then cycle it
            log.info(
                f"{domain}: is {state_text}, waking it so it can be "
                f"power-cycled back onto {network_name}")

            # a pmsuspended domain is asleep inside the guest OS; virsh resume
            # only lifts a libvirt-level pause and does nothing for it
            command = 'dompmwakeup' if 'pmsuspended' in state_text else 'resume'
            woken = virsh.execute(command, domain, hide=True, warn=True)
            if not woken.ok:
                log.warning(
                    f"{domain}: {command} failed ({woken.stderr.strip()}), "
                    f"the power cycle will have to force it off")

            return 'cold' if self._power_cycle(virsh, domain) else 'failed'

        if 'running' not in state_text:
            return 'skipped'

        if self._hot_replug(virsh, domain, network_name, interfaces):
            log.info(f"{domain}: re-attached to {network_name} without a reboot")
            return 'hot'

        log.info(
            f"{domain}: hot re-attach unavailable, power-cycling to restore "
            f"the link to {network_name}")
        return 'cold' if self._power_cycle(virsh, domain) else 'failed'

    @staticmethod
    def _interface_element(virsh, domain: str, mac: str) -> str | None:
        """
        Return the domain's own ``<interface>`` element for *mac*.

        Re-attaching a hand-built element would drop the pci address, mtu,
        driver options and boot order, so the nic would come back in a
        different slot and the guest's predictable interface name would change
        under it. Round-tripping libvirt's own element keeps the slot.
        """
        dumped = virsh.execute("dumpxml", domain, hide=True, warn=True)
        if not dumped.ok:
            return None
        try:
            root = ET.fromstring(dumped.stdout)
        except ET.ParseError:
            return None

        for interface in root.findall('./devices/interface'):
            element_mac = interface.find('mac')
            if element_mac is not None and \
                    (element_mac.get('address') or '').lower() == mac.lower():
                return ET.tostring(interface, encoding='unicode')
        return None

    @classmethod
    def _hot_replug(cls, virsh, domain: str, network_name: str,
                    interfaces: list[dict]) -> bool:
        """Detach and re-attach each interface. False if any step fails."""
        for interface in interfaces:
            element = cls._interface_element(virsh, domain, interface['mac'])
            if element is None:
                log.debug(
                    f"{domain}: could not read the interface element for "
                    f"{interface['mac']}")
                return False

            temp = tempfile.NamedTemporaryFile(
                mode='w', suffix='.xml', prefix='boxman-iface-', delete=False)
            try:
                temp.write(element)
                temp.close()

                detached = virsh.execute(
                    "detach-device", domain, temp.name, "--live",
                    hide=True, warn=True)
                if not detached.ok:
                    return False

                # detach-device returns once the unplug has been *requested*;
                # the guest still has to acknowledge it. Attaching the same mac
                # before it is gone is rejected as a duplicate, which would
                # send a guest that could have been fixed in place into a
                # needless reboot
                if not cls._wait_for_detach(virsh, domain, interface['mac']):
                    log.debug(
                        f"{domain}: interface {interface['mac']} did not go "
                        f"away after the detach request")
                    return False

                attached = virsh.execute(
                    "attach-device", domain, temp.name, "--live",
                    hide=True, warn=True)
                if not attached.ok:
                    # the interface is gone now, so only a power cycle can
                    # bring it back -- say so rather than reporting success
                    log.warning(
                        f"{domain}: interface {interface['mac']} was detached "
                        f"but could not be re-attached")
                    return False
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)

        return True

    @staticmethod
    def _wait_for_detach(virsh, domain: str, mac: str,
                         timeout: int = 10) -> bool:
        """Poll until *mac* is no longer listed on the running domain."""
        waited = 0
        while waited < timeout:
            iflist = virsh.execute("domiflist", domain, hide=True, warn=True)
            if not iflist.ok:
                return False
            if mac.lower() not in iflist.stdout.lower():
                return True
            time.sleep(1)
            waited += 1
        return False

    @staticmethod
    def _power_cycle(virsh, domain: str, timeout: int = 120) -> bool:
        """Shut the domain down gracefully (force after *timeout*) and start it."""
        virsh.execute("shutdown", domain, hide=True, warn=True)
        shutdown_and_wait(virsh, domain, timeout=timeout, logger=log)
        return virsh.execute("start", domain, hide=True, warn=True).ok

    def plan_network(self,
                     name: str = None,
                     info: dict[str, Any] | None = None,
                     bridges_to_come: Collection[str] = ()) -> dict[str, Any]:
        """
        Compare a configured network against its live libvirt definition.

        Args:
            name: the fully qualified network name
            info: the network block from the configuration
            bridges_to_come: host bridges that will be there and up by the
                time the plan is carried out, so are not asked for now (a
                dry run makes none)

        Returns:
            A plan dict as described in
            :func:`boxman.providers.libvirt.net_reconcile.diff_network`, with
            an extra ``create`` action when the network does not exist yet and
            an ``attached_vms`` list when it would have to be recreated.
        """
        # assign_new_bridge=False so that inspecting an existing network does
        # not consume a fresh virbrX for a network that already has one
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context)
        network.validate_definition()
        if network.bridge_name not in bridges_to_come:
            network.validate_runtime_prerequisites()

        empty = {'structural': [], 'host_ops': [], 'range_ops': [],
                 'attached_vms': [], 'actual': {}, 'inactive': False}

        defined = network.exists()
        if defined is None:
            # libvirt could not be asked at all (daemon down, socket
            # permissions, the runtime container stopped). That is emphatically
            # not "the network is missing", and creating it would be wrong
            log.error(
                f"network {name}: libvirt could not be queried, skipping it")
            return {'action': 'error', **empty}

        if not defined:
            return {'action': 'create', **empty}

        actual_xml = network.dump_xml()
        if actual_xml is None:
            log.error(
                f"network {name}: is defined but its XML could not be read, "
                f"skipping it")
            return {'action': 'error', **empty}

        actual = net_reconcile.parse_network_xml(actual_xml)
        desired = net_reconcile.desired_state(network)
        plan = net_reconcile.diff_network(desired, actual)

        ownership_conflict = net_reconcile.bridge_ownership_conflict(
            desired, actual,
            desired_bridge_is_pinned=network.pinned_bridge_name is not None)
        if ownership_conflict:
            raise ConfigError(f"network {name}: {ownership_conflict}")

        # When moving from an external bridge to an auto-named managed
        # nat/route/isolated network, reserve the replacement name while the
        # old network is still visible. Otherwise removal may make an external
        # ``virbr0`` look available and the new managed network will try to
        # claim it.
        if (plan['action'] == 'recreate'
                and actual.get('mode') == 'bridge'
                and desired.get('mode') in net_reconcile.MANAGED_BRIDGE_MODES
                and network.pinned_bridge_name is None):
            replacement = Network(
                name=name,
                info=info,
                provider_config=self.provider_config,
                assign_new_bridge=True,
                project_context=self.project_context)
            plan['replacement_bridge_name'] = replacement.bridge_name

        # the caller needs the state as it is on disk, not only the diff: a
        # recreate has to tear down the iptables rules belonging to the network
        # that is there now, which may be a different mode or subnet than the
        # one being defined in its place
        plan['actual'] = actual
        plan['attached_vms'] = (
            network.attached_domains() if plan['action'] == 'recreate' else [])

        # a defined network that is not running is drift too, and the content
        # diff cannot see it: a VM wired to it fails to start with "network is
        # not active". Happens after a manual `virsh net-destroy` or a host
        # reboot with autostart off
        plan['inactive'] = not network.is_active()
        if plan['inactive'] and plan['action'] == 'none':
            plan['action'] = 'live'

        return plan

    def start_network(self,
                      name: str = None,
                      info: dict[str, Any] | None = None) -> bool:
        """Start a defined-but-stopped network."""
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context)
        return network.start()

    def reconcile_network_isolation(self,
                                    name: str = None,
                                    info: dict[str, Any] | None = None,
                                    check_only: bool = False) -> str:
        """
        Re-assert the host isolation of a routed network.

        The rules are in-memory iptables state, so a host reboot or a manual
        flush drops them while libvirt autostarts the network again -- the
        network then comes back up unprotected and stays that way until
        something re-applies them. Nothing did, before this.

        Returns ``skipped``, ``ok``, ``drifted``, ``repaired`` or ``failed``.
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context)
        return network.reconcile_isolation(check_only=check_only)

    def apply_network_live_plan(self,
                                name: str = None,
                                info: dict[str, Any] | None = None,
                                plan: dict[str, Any] | None = None) -> bool:
        """
        Apply the live half of a plan to an existing network.

        Args:
            name: the fully qualified network name
            info: the network block from the configuration
            plan: the plan returned by :meth:`plan_network`

        Returns:
            True when every ``net-update`` succeeded.
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context)

        return network.apply_live_plan(plan or {})

    def network_attached_domains(self, name: str) -> list[str]:
        """
        The domains whose interfaces use the network *name*.

        Asked before removing a network the config no longer declares: the
        removal deletes the bridge, so a guest still attached to it is
        left with a dead nic.

        Args:
            name: the fully qualified network name.

        Returns:
            list: domain names, empty when nothing is attached.

        Raises:
            NetworkError: when the domains, or the interfaces of one of
                them, could not be listed -- which is not "none attached".
        """
        network = Network(
            name=name,
            info={},
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context,
        )
        return network.attached_domains(strict=True)

    def _listed_network_names(self, virsh: VirshCommand) -> list[str]:
        """
        Every network libvirt has defined, running or not.

        Raises:
            NetworkError: when libvirt could not be asked. That is not "no
                networks", and a removal deciding on it must stop.
        """
        result = virsh.execute("net-list", "--all", "--name",
                               hide=True, warn=True)
        if not result.ok:
            raise NetworkError(
                f"could not list the libvirt networks: "
                f"{(result.stderr or '').strip() or '(no stderr)'}")
        return [line.strip() for line in result.stdout.splitlines()
                if line.strip()]

    def network_uuids(self, names) -> dict[str, str]:
        """
        The UUID of each network of *names* that libvirt has defined,
        running or not. One it does not have is not in the answer.

        Raises:
            NetworkError: when the networks could not be listed, or the
                UUID of one that is there could not be read. Neither is "no
                such network".
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        listed = set(self._listed_network_names(virsh))
        uuids = {}
        for name in names:
            if name not in listed:
                continue
            result = virsh.execute("net-uuid", name, hide=True, warn=True)
            uid = (result.stdout or '').strip() if result.ok else ''
            if not uid:
                raise NetworkError(
                    f"network {name}: is defined but its UUID could not be "
                    f"read: {(result.stderr or '').strip() or '(no output)'}")
            uuids[name] = uid
        return uuids

    @staticmethod
    def _read_network_state(virsh: VirshCommand, name: str) -> dict[str, Any]:
        """
        A defined network's live XML, parsed.

        Raises:
            NetworkError: when the XML could not be read or parsed.
        """
        result = virsh.execute("net-dumpxml", name, hide=True, warn=True)
        if not result.ok or not (result.stdout or '').strip():
            raise NetworkError(
                f"network {name}: is defined but its XML could not be read: "
                f"{(result.stderr or '').strip() or '(no output)'}")
        try:
            return net_reconcile.parse_network_xml(result.stdout)
        except ET.ParseError as exc:
            raise NetworkError(
                f"network {name}: its XML could not be parsed: {exc}") from exc

    def live_network_state(self, name: str) -> dict[str, Any] | None:
        """
        The network *name* as libvirt has it defined, from its live XML.

        The cache records a network's address and bridge but not its mode,
        and the mode decides whether removing it also has to tear down
        iptables rules. Reading the definition avoids guessing -- and so
        does refusing to answer: a mode that cannot be read must not come
        back as "no mode", which ``Network`` would take for ``nat``.

        Args:
            name: the fully qualified network name.

        Returns:
            dict: the state :func:`net_reconcile.parse_network_xml` returns
            (``mode``, ``bridge_name``, ``ip_address``, ...), or None when a
            successful listing shows the network is not defined.

        Raises:
            NetworkError: when libvirt could not be asked, or the network is
                defined but its XML could not be read or parsed.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        if name not in self._listed_network_names(virsh):
            return None
        return self._read_network_state(virsh, name)

    def network_bridges(self) -> dict[str, str | None]:
        """
        The bridge of every network libvirt has defined.

        Asked before withdrawing the isolation rules of a network that is
        no longer defined: those rules are keyed on a bridge name, and one
        that another network now holds would have that network's rules
        withdrawn instead.

        Returns:
            dict: ``{network name: bridge name or None}``.

        Raises:
            NetworkError: when the listing, or any one definition, could not
                be read. A partial answer could miss exactly the holder.
        """
        virsh = VirshCommand(provider_config=self.provider_config)
        return {
            network: self._read_network_state(virsh, network).get('bridge_name')
            for network in self._listed_network_names(virsh)
        }

    def remove_network(self,
                       name: str = None,
                       info: dict[str, Any] | None = None) -> bool:
        """
        Complete removal of a network: destroy and undefine.

        Args:
            name: The name of the network

        Returns:
            True if successful, False otherwise
        """
        network = Network(
            name=name,
            info=info,
            provider_config=self.provider_config,
            assign_new_bridge=False,
            project_context=self.project_context
        )
        status = network.remove_network()
        return status
