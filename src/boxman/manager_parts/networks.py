"""Network lifecycle (define/reconcile/destroy) for BoxmanManager."""





import os
import time
from typing import Any

from boxman.exceptions import ConfigError, NetworkError
from boxman.hostnet import shared_bridges
from boxman.providers import primary_provider_type, provider_spec
from boxman.providers.libvirt import net_reconcile


class NetworksMixin:

    def define_networks(self) -> None:
        """
        Define the networks specified in the cluster configuration (sequential).

        Networks must be defined one at a time because bridge name assignment
        (virbrX) is a shared resource: each definition must be committed to
        libvirt and the cache before the next network picks its bridge name,
        otherwise two concurrent processes can both select the same bridge index
        and the second net-define fails with "bridge name already in use".

        A definition the host refuses (``RuntimeError``: a bridge another
        network holds, a conflict with a network the cache has) is a
        ``NetworkError``, as the reconcile of a project that is there
        already reports it: one line and exit 2, not a traceback. A value
        the network cannot take (a ``bridge.stp`` typo) does not get here:
        ``validate_network_config()`` refused it before anything was made.
        """
        for cluster_name, cluster in self._vm_clusters.items():
            for network_name, network_info in (cluster.get('networks') or {}).items():
                _network_name = self.full_network_name(
                    project_config=self.config,
                    cluster_name=cluster_name,
                    network_name=network_name
                )
                label = f"{cluster_name}/{network_name}"
                try:
                    defined = self.session_for_cluster(cluster_name).define_network(
                        name=_network_name,
                        info=network_info,
                        workdir=cluster['workdir']
                    )
                except RuntimeError as exc:
                    raise NetworkError(
                        f"network {label} could not be defined: {exc}") from exc
                if not defined:
                    # Dropping this status is how `provision` -- and therefore
                    # every project's *first* `up`, which routes through it --
                    # reported "defined network …" for a network libvirt had
                    # rolled back, then went on to clone VMs and attach them
                    # to something that does not exist. Only the second `up`
                    # onward gets the guarded reconcile path.
                    raise NetworkError(
                        f"network {_network_name} could not be defined in "
                        f"{cluster['workdir']}; see the preceding libvirt "
                        f"error. Not continuing: the VMs about to be cloned "
                        f"would be attached to a network that does not exist.")
                self.logger.status(f"defined network {_network_name} in {cluster['workdir']}")

    def validate_network_config(self) -> None:
        """
        Check the networks boxman makes for this project from the config
        alone, asking libvirt nothing: ``provision`` (so a first ``up``),
        ``up`` on a project that is there, and ``update`` run it with their
        other config-only checks.

        A network was checked only where it was defined: on a first ``up``,
        after the project was registered in the cache and its templates
        built, so the ``up`` after the fix needed ``--force``. So was a
        ``shared_networks:`` entry, where its bridge was made: first, any
        project's (:meth:`validate_shared_networks`).

        Raises:
            ConfigError: naming each network as ``cluster/network``, or the
                shared network's entry.
        """
        self.validate_shared_networks()
        networks = {
            f"{cluster_name}/{network_name}": network_info
            for cluster_name, cluster in (self.config.get('clusters') or {}).items()
            if self._has_networks(cluster_name)
            for network_name, network_info in (cluster.get('networks') or {}).items()}
        if not networks:
            return
        session = self._networks_session()
        if session is not None:
            session.validate_networks(networks)

    def _has_networks(self, cluster_name: str) -> bool:
        """
        Whether the ``networks:`` of *cluster_name* are networks for boxman
        to reconcile: its provider has the ``networks`` capability
        (:attr:`boxman.providers.ProviderSpec.capabilities`). A
        docker-compose cluster's are Docker's, which ``docker compose``
        makes; a libvirt network of that name would be a stray.
        """
        return self.cluster_can(cluster_name, 'networks')

    def _networks_session(self):
        """
        The session of the project's networks as a whole: the one the
        clusters with networks (:meth:`_has_networks`) share. It removes the
        networks dropped from the config, which belong to no cluster any
        more. Not the default session: on a project that names
        docker-compose first under ``provider:``, that one has no networks,
        and the libvirt clusters' networks were left alone.

        Returns:
            That session, or None when no session keeps the project's
            networks: there is no reconciling to do at all. With no cluster
            whose provider has ``networks`` (or with clusters of more than
            one such provider), it is the default session when the
            project's own provider has ``networks``, which is how a project
            of docker-compose clusters with no ``provider:`` section, whose
            default session is libvirt's, still has the networks it once
            provisioned reported.
        """
        session = self._shared_session(
            [name for name in (self.config.get('clusters') or {})
             if self._has_networks(name)])
        if session is not self.provider:
            return session
        spec = provider_spec(primary_provider_type(self.config))
        return session if spec is not None and 'networks' in spec.capabilities else None

    def reconcile_networks(self,
                           dry_run: bool = False,
                           allow_recreate: bool = False,
                           auto_accept: bool = False,
                           prune: bool = False) -> dict[str, str]:
        """
        Bring the libvirt networks in line with the configuration: those of
        the clusters whose provider has networks (:meth:`_has_networks`).

        Three outcomes per network, decided by comparing the configuration
        against ``virsh net-dumpxml``:

        - **create** -- the network is not defined yet. Defined and started.
        - **live** -- only the dhcp reservations or the dhcp range differ.
          Applied with ``virsh net-update ... --live --config``: dnsmasq is
          reloaded, the bridge stays up, no guest is disturbed.
        - **recreate** -- the forward mode, address, netmask, bridge or mac
          differ. libvirt cannot change these in place, so the network has to
          be destroyed and defined again. That deletes the bridge and leaves
          attached guests with a dead nic, so it only happens with
          *allow_recreate*, and the guests are re-attached afterwards.

        A network the project provisioned but no longer declares is
        reported every run, and removed only with *prune* — see
        :meth:`_prune_orphaned_networks`.

        Args:
            dry_run: report the plan and change nothing
            allow_recreate: permit the disruptive path
            auto_accept: skip the confirmation prompt for a recreate
            prune: remove networks dropped from the config, rather than
                only reporting them

        Returns:
            A mapping of network name to the action taken: one of ``created``,
            ``updated``, ``recreated``, ``skipped``, ``failed`` or
            ``removed``.
        """
        if self._networks_session() is None:
            self.logger.debug(
                "provider does not support network reconciliation, skipping")
            return {}

        results: dict[str, str] = self._prune_orphaned_networks(
            dry_run=dry_run, prune=prune)
        # a dry run's plan is what it was asked to show: printed by default
        say = self.logger.status if dry_run else self.logger.info
        # the shared bridges are up by now, unless this is a dry run: a
        # network on one is planned as it will be then
        bridges_to_come = self._shared_bridge_names() if dry_run else set()

        for cluster_name, cluster in self.config['clusters'].items():
            if not self._has_networks(cluster_name):
                continue
            # each cluster's networks through its own session
            session = self.session_for_cluster(cluster_name)
            for network_name, network_info in (cluster.get('networks') or {}).items():
                full_name = self.full_network_name(
                    project_config=self.config,
                    cluster_name=cluster_name,
                    network_name=network_name)

                try:
                    plan = session.plan_network(
                        name=full_name, info=network_info,
                        bridges_to_come=bridges_to_come)
                except (ConfigError, ValueError) as exc:
                    # the network block itself does not validate (a bad dhcp
                    # reservation, say). Report it against the network it came
                    # from and carry on: the other networks, and the VMs, are
                    # not necessarily affected
                    self.logger.error(
                        f"network {network_name}: {exc}")
                    results[full_name] = 'failed'
                    continue

                if plan['action'] == 'none':
                    continue

                # two clusters may each hold a network called 'mgmt', so the
                # logs carry the cluster as well
                label = f"{cluster_name}/{network_name}"

                if plan['action'] == 'error':
                    results[full_name] = 'failed'
                    continue

                for line in net_reconcile.describe_plan(label, plan):
                    say(line)

                if plan['action'] == 'create':
                    say(f"network {label}: not defined yet")
                    if dry_run:
                        results[full_name] = 'skipped'
                        continue
                    results[full_name] = self._define_network(
                        session, label=label, full_name=full_name,
                        network_info=network_info, workdir=cluster['workdir'])

                elif plan['action'] == 'live':
                    if dry_run:
                        if plan.get('inactive'):
                            self.logger.status(
                                f"[dry-run] network {label}: is defined but "
                                f"not running, would start it")
                        results[full_name] = 'skipped'
                        continue

                    ok = True
                    if plan.get('inactive'):
                        self.logger.info(
                            f"network {label}: is defined but not running, "
                            f"starting it")
                        ok = session.start_network(
                            name=full_name, info=network_info)

                    if ok and (plan['host_ops'] or plan['range_ops']):
                        ok = session.apply_network_live_plan(
                            name=full_name, info=network_info, plan=plan)
                    results[full_name] = 'updated' if ok else 'failed'

                elif plan['action'] == 'recreate':
                    results[full_name] = self._recreate_network(
                        session,
                        cluster=cluster,
                        network_name=label,
                        full_name=full_name,
                        network_info=network_info,
                        plan=plan,
                        dry_run=dry_run,
                        allow_recreate=allow_recreate,
                        auto_accept=auto_accept)

        # a hooked `up` records the networks it created (manager_parts/hooks.py)
        created = getattr(self, '_networks_created', None)
        if created is not None and not dry_run:
            created.update(name for name, outcome in results.items()
                           if outcome in ('created', 'recreated', 'partial'))

        # Isolation rules are host iptables state, not libvirt state, so they
        # do not survive a reboot or a manual flush while the network itself
        # autostarts happily without them. Re-assert them on every reconcile
        # rather than only at define time.
        for full_name, outcome in self._reconcile_network_isolation(
                dry_run=dry_run).items():
            # an unisolated routed network is a failed network: without this
            # `up` exits 0 while the guests can reach the host
            if outcome == 'failed':
                results[full_name] = 'failed'

        return results

    def _reconcile_network_isolation(
            self, dry_run: bool = False) -> dict[str, str]:
        """
        Re-apply the host isolation of every routed network in the config
        that :meth:`reconcile_networks` reconciles.

        Reported rather than done silently: a routed network that lost its
        rules has been reachable from the host, and from the guests' point of
        view unisolated, for however long it was up. That is worth a warning
        even though it is being fixed here and now.
        """
        outcomes: dict[str, str] = {}
        if self._networks_session() is None:
            return outcomes

        for cluster_name, cluster in self.config['clusters'].items():
            if not self._has_networks(cluster_name):
                continue
            session = self.session_for_cluster(cluster_name)
            for network_name, network_info in (cluster.get('networks') or {}).items():
                if (network_info or {}).get('mode') != 'route':
                    continue
                label = f"{cluster_name}/{network_name}"
                full_name = self.full_network_name(
                    project_config=self.config,
                    cluster_name=cluster_name,
                    network_name=network_name)
                try:
                    outcome = session.reconcile_network_isolation(
                        name=full_name, info=network_info,
                        check_only=dry_run)
                except Exception as exc:
                    self.logger.error(
                        f"network {label}: could not check isolation rules: {exc}")
                    outcomes[full_name] = 'failed'
                    continue
                outcomes[full_name] = outcome

                if outcome == 'absent':
                    # the network is not defined; its own failure was already
                    # reported by the define path
                    self.logger.debug(
                        f"network {label}: not defined, isolation not applicable")
                elif outcome == 'repaired':
                    self.logger.warning(
                        f"network {label}: isolation rules were missing and "
                        f"have been re-applied. A routed network is left "
                        f"unprotected between a host reboot and the next "
                        f"boxman run.")
                elif outcome == 'drifted':
                    self.logger.warning(
                        f"[dry-run] network {label}: isolation rules are "
                        f"missing; they would be re-applied.")
                elif outcome == 'failed':
                    self.logger.error(
                        f"network {label}: could not apply isolation rules")

        return outcomes

    def _declared_network_names(self) -> set:
        """
        The full names of every network this project's config declares
        for boxman to reconcile: those of the clusters
        :meth:`reconcile_networks` walks.

        A network that an earlier boxman made for another cluster, one whose
        provider has no networks, is therefore not declared: it is reported
        as orphaned, and ``--prune-networks`` removes it. A cluster this
        command leaves out (:meth:`leave_out`) still declares its own.

        Returns:
            set: fully qualified network names.
        """
        return {
            self.full_network_name(project_config=self.config,
                                   cluster_name=cluster_name,
                                   network_name=network_name)
            for cluster_name, cluster in (self.config.get('clusters') or {}).items()
            if self._has_networks(cluster_name)
            for network_name in (cluster.get('networks') or {})
        }

    def _orphaned_networks(self) -> dict:
        """
        Networks this project provisioned and no longer declares.

        Every lifecycle loop iterates the *declared* networks, so one
        dropped from ``conf.yml`` is by construction absent from all of
        them: it stays defined and active, holding its bridge and subnet,
        and ``check_network_exists`` counts its cache record as a conflict
        against any later network of the same name (#189).

        The cache is the record of what was provisioned. Only this
        project's own entries are considered, and only those whose name
        carries this project's prefix — a ``project::cluster::net``
        reference resolves to *another* project's network, which this
        project may use but does not own.

        Returns:
            dict: ``{full_name: cached_info}`` for each orphan, empty when
            the declared set accounts for everything provisioned.
        """
        project = (self.config or {}).get('project')
        if not project:
            return {}

        try:
            self.cache.read_projects_cache()
        except (OSError, ValueError) as exc:
            # an unreadable cache is not an empty one; saying "nothing was
            # provisioned" here would hide every orphan there is
            self.logger.warning(
                f"could not read the projects cache ({exc}); not checking "
                f"for networks dropped from the config")
            return {}

        entry = (self.cache.projects or {}).get(project) or {}
        provisioned = entry.get('networks') or {}
        if not provisioned:
            return {}

        declared = self._declared_network_names()
        owned_prefix = f'bprj__{project}__bprj__'
        return {
            name: info for name, info in provisioned.items()
            if name not in declared and name.startswith(owned_prefix)
        }

    def _prune_orphaned_networks(self,
                                 dry_run: bool = False,
                                 prune: bool = False) -> dict[str, str]:
        """
        Report — and with *prune*, remove — networks dropped from the config.

        Removing a network from ``conf.yml`` used to leak it: every
        lifecycle loop iterates the declared networks, so the dropped one
        was destroyed by nothing, kept its bridge and subnet, and its cache
        record then counted as a conflict against any later network of the
        same name (#189).

        Reporting is unconditional because the leak is otherwise invisible;
        removal is not, because a network is infrastructure and guests may
        still be attached to it. A network with attached domains is never
        removed even under *prune* — the guests would be left with a dead
        nic — and the refusal names them. Nor is one whose attachments
        could not be determined: under *prune* that is a failure, since the
        removal that was asked for could not be done safely.

        Args:
            dry_run: say what would happen and change nothing.
            prune: actually remove the orphans.

        Returns:
            dict: ``{full_name: outcome}`` for each orphan — ``removed``,
            ``failed``, or ``skipped`` when it was only reported.
        """
        orphans = self._orphaned_networks()
        if not orphans:
            return {}

        results: dict[str, str] = {}
        for full_name, cached in sorted(orphans.items()):
            gone = self._why_orphaned(full_name)
            attached, unknown = self._attached_domains(full_name)
            if unknown:
                removing = prune and not dry_run
                (self.logger.error if removing else self.logger.warning)(
                    f"{gone}, but whether guests are still attached to it "
                    f"could not be determined ({unknown}); not removing it.")
                results[full_name] = 'failed' if removing else 'skipped'
                continue

            if attached:
                self.logger.warning(
                    f"{gone} but "
                    f"{len(attached)} guest(s) are still attached to it "
                    f"({', '.join(sorted(attached))}); leaving it alone. "
                    f"Detach or destroy them first.")
                results[full_name] = 'skipped'
                continue

            if not prune:
                self.logger.warning(
                    f"{gone} but is still defined (bridge "
                    f"{cached.get('bridge_name') or 'unknown'}). It is "
                    f"holding its bridge and subnet, and will collide with a "
                    f"later network of the same name. Remove it with "
                    f"`boxman up --prune-networks`.")
                results[full_name] = 'skipped'
                continue

            if dry_run:
                self.logger.info(f"[dry-run] would remove network {full_name}")
                results[full_name] = 'skipped'
                continue

            results[full_name] = self._remove_orphaned_network(
                full_name, cached)

        return results

    def _why_orphaned(self, full_name: str) -> str:
        """
        How what is said of the orphan *full_name* begins: a network
        dropped from the config, or one an earlier boxman made for a
        cluster whose provider has no networks of boxman's, which the
        config still declares under that name for its own provider (a
        docker-compose cluster's are Docker's).
        """
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            if self._has_networks(cluster_name):
                continue
            for network_name in (cluster.get('networks') or {}):
                if self.full_network_name(project_config=self.config,
                                          cluster_name=cluster_name,
                                          network_name=network_name) == full_name:
                    return (f"network {full_name} is no longer one of the "
                            f"project's libvirt networks ({cluster_name}'s "
                            f"{network_name} is declared for "
                            f"{self.provider_type_for_cluster(cluster_name)}, "
                            f"which makes no libvirt network)")
        return f"network {full_name} is no longer in the config"

    def _attached_domains(self, full_name: str) -> tuple[list, str | None]:
        """
        The guests attached to *full_name*, as the provider reports them.

        An empty list from a provider that cannot answer is the dangerous
        direction here — it reads as "nothing is attached" and lets the
        removal proceed — so a provider without the capability, or one that
        fails to answer, is reported as an unknown rather than as an empty
        list.

        Args:
            full_name: the fully qualified network name.

        Returns:
            tuple: ``(domain names, None)``, or ``([], reason)`` when the
            question could not be answered.
        """
        # a network dropped from the config is no cluster's any more
        session = self._networks_session()
        if session is None:
            return [], 'the provider does not report attachments'
        try:
            return list(session.network_attached_domains(full_name)), None
        except Exception as exc:
            return [], f'{type(exc).__name__}: {exc}'

    def _record_orphan_state(self, full_name: str, mode: str,
                             bridge_name: str | None) -> None:
        """
        Write a network's live forward mode and bridge into its cache entry.

        ``remove_network`` undefines a network before it withdraws a routed
        network's isolation rules, so a removal that fails between the two
        leaves no definition to read the mode from on the next run. The
        record is what lets that run finish the teardown rather than guess.

        Raises:
            KeyError: when the entry is no longer in the cache.
            OSError, ValueError: when the cache cannot be read or written.
        """
        self.cache.read_projects_cache()
        record = self.cache.projects[self.config['project']]['networks'][full_name]
        if (record.get('mode') == mode
                and (not bridge_name or record.get('bridge_name') == bridge_name)):
            return
        record['mode'] = mode
        if bridge_name:
            record['bridge_name'] = bridge_name
        self.cache.write_projects_cache()

    def _orphan_teardown_info(self, full_name: str,
                              cached: dict) -> dict | None:
        """
        Describe an orphaned network for ``remove_network``, or refuse to.

        The forward mode decides whether removal also withdraws iptables
        rules -- only ``route`` has boxman-owned ones -- and ``Network``
        takes a missing mode for ``nat``, which skips exactly that teardown.
        So the mode is never left out and never guessed:

        - a defined network is described from its *live* definition, and
          that mode and bridge are recorded in the cache entry before
          anything is torn down;
        - a network libvirt no longer has is described from that record --
          left by an earlier removal that stopped half way -- and a routed
          one only while no defined network holds its bridge, whose rules
          would otherwise be the ones withdrawn;
        - anything that cannot be read, or was never recorded, is a refusal.

        Args:
            full_name: the fully qualified network name.
            cached: its cache record.

        Returns:
            dict: the ``info`` for ``remove_network``, or None when it must
            not be removed; the reason has been logged.
        """
        def refuse(reason: str) -> None:
            self.logger.error(
                f"not removing the orphaned network {full_name}: {reason}. "
                f"Its cache entry is kept, so it is reported again on the "
                f"next run.")

        # None, or a session whose provider has networks, which answers
        # both questions below
        session = self._networks_session()
        if session is None:
            refuse("the provider cannot report its live definition, so its "
                   "forward mode is unknown")
            return None
        try:
            actual = session.live_network_state(full_name)
        except Exception as exc:
            refuse(f"its live definition could not be read "
                   f"({type(exc).__name__}: {exc}), and its forward mode "
                   f"decides whether isolation rules have to be removed too")
            return None

        if actual is not None:
            # a live definition always names a mode: one without <forward>
            # is 'isolated', which never carries boxman's route rules
            mode, bridge = actual.get('mode'), actual.get('bridge_name')
            if mode == 'route' and not bridge:
                refuse("it is a routed network with no bridge in its live "
                       "definition, so its isolation rules cannot be found")
                return None
            try:
                self._record_orphan_state(full_name, mode, bridge)
            except (KeyError, OSError, ValueError) as exc:
                refuse(f"its forward mode could not be recorded in the "
                       f"projects cache first ({type(exc).__name__}: {exc})")
                return None
            return self._teardown_info({'actual': actual}, cached)

        mode, bridge = cached.get('mode'), cached.get('bridge_name')
        if not mode:
            refuse(f"libvirt no longer has it and its forward mode was never "
                   f"recorded, so whether it left isolation rules on bridge "
                   f"{bridge or '(unknown)'} cannot be told. Check for "
                   f"BXM_ISO_* chains on that bridge and remove the entry "
                   f"from the projects cache by hand")
            return None

        info: dict[str, Any] = {'mode': mode}
        if mode == 'route':
            if not bridge:
                refuse("it was a routed network and no bridge is recorded "
                       "for it, so its isolation rules cannot be found")
                return None
            try:
                holders = sorted(name for name, held in
                                 session.network_bridges().items()
                                 if held == bridge)
            except Exception as exc:
                refuse(f"whether another network now holds bridge {bridge} "
                       f"could not be determined ({type(exc).__name__}: "
                       f"{exc})")
                return None
            if holders:
                refuse(f"bridge {bridge} now belongs to "
                       f"{', '.join(holders)}, and withdrawing the isolation "
                       f"rules on it would withdraw that network's")
                return None
        if bridge:
            info['bridge'] = {'name': bridge}
        return info

    def _remove_orphaned_network(self, full_name: str, cached: dict) -> str:
        """
        Remove one orphaned network and forget its cache entry.

        See :meth:`_orphan_teardown_info` for how the network is described
        to the removal, and when it is not removed at all.

        Args:
            full_name: the fully qualified network name.
            cached: its cache record, for the address and bridge.

        Returns:
            str: ``removed`` or ``failed``.
        """
        info = self._orphan_teardown_info(full_name, cached)
        if info is None:
            return 'failed'

        try:
            removed = self._networks_session().remove_network(
                name=full_name, info=info)
        except Exception as exc:
            self.logger.error(
                f"failed to remove the orphaned network {full_name}: "
                f"{type(exc).__name__}: {exc}. Its cache entry is kept so the "
                f"next run tries again.")
            return 'failed'

        if not removed:
            self.logger.error(
                f"failed to remove the orphaned network {full_name} "
                f"completely. Its cache entry is kept so the next run tries "
                f"again.")
            return 'failed'

        self.logger.info(
            f"removed network {full_name}, which is no longer in the config")
        self._forget_cached_network(full_name)
        return 'removed'

    def report_network_results(self, results: dict[str, str]) -> None:
        """
        Log the outcome of a reconcile, loudly for the ones that went wrong.

        ``failed`` and ``partial`` would otherwise be buried: the caller
        carries on either way, so this is the only place a user learns that a
        network did not come back or that a guest is still disconnected.
        """
        if not results:
            return

        for full_name, outcome in sorted(results.items()):
            if outcome == 'failed':
                self.logger.error(f"network {full_name}: {outcome}")
            elif outcome == 'partial':
                self.logger.warning(
                    f"network {full_name}: recreated, but at least one VM "
                    f"could not be reconnected")
            elif outcome == 'skipped':
                # nothing was done to it: a dry run, its plan said above, or
                # a change the run was not allowed to make, warned about
                self.logger.info(f"network {full_name}: {outcome}")
            else:
                # what was done to it (created, updated, recreated,
                # removed): printed by default
                self.logger.status(f"network {full_name}: {outcome}")

    def raise_on_network_failures(self, results: dict[str, str]) -> None:
        """
        Turn failed networks into a failed run.

        Reporting alone is not enough: a routed network that could not be
        isolated, or one that could not be defined at all, leaves guests
        without the connectivity -- or the containment -- the configuration
        asked for. Continuing to exit 0 makes that look like success.
        """
        failed = sorted(name for name, outcome in results.items()
                        if outcome == 'failed')
        if failed:
            raise NetworkError(
                f"{len(failed)} network(s) could not be brought to the "
                f"configured state: {', '.join(failed)}")

    def _vms_worth_waiting_for(self) -> list[str]:
        """
        Project VMs minus the ones a recreate could not reconnect, and minus
        the ones known not to be running.

        Waiting on a guest we already reported as unreachable only burns the
        whole timeout before saying what we already knew. The same goes for
        a guest that is not running: a recreate leaves a shut-off domain
        shut off, so it has no lease coming (#223). When the states cannot
        be read, every VM is waited for, as before.
        """
        unreachable = getattr(self, '_reattach_failed_vms', set())
        names = set(self._get_project_vm_names()) - unreachable
        states = self._vm_states_if_known()
        if states is not None:
            names = {name for name in names
                     if states.get(name, 'not defined')
                     not in self._NOT_RUNNING_STATES}
        return sorted(names)

    @staticmethod
    def _hands_out_addresses(network_info: dict[str, Any] | None) -> bool:
        """
        Whether a network with this config hands out addresses itself: it
        declares a DHCP range or reservations, and is not an existing host
        bridge (``mode: bridge``), where DHCP is somebody else's. The test
        the libvirt network applies to what it is given
        (``Network._dhcp_is_declared``), asked of the config.
        """
        info = network_info or {}
        if info.get('mode') == 'bridge':
            return False
        dhcp = (info.get('ip') or {}).get('dhcp') or {}
        lease_range = dhcp.get('range') or {}
        return bool((lease_range.get('start') and lease_range.get('end'))
                    or dhcp.get('hosts'))

    def _network_names(self, which) -> set[str]:
        """The full names of the project's networks whose config *which*
        accepts, in the clusters whose networks are boxman's."""
        names = set()
        for cluster_name, cluster in self._vm_clusters.items():
            for network_name, network_info in (
                    cluster.get('networks') or {}).items():
                if which(network_info) and self._has_networks(cluster_name):
                    names.add(self.full_network_name(
                        project_config=self.config,
                        cluster_name=cluster_name,
                        network_name=network_name))
        return names

    def _dhcp_network_names(self) -> set[str]:
        """The full names of the project's networks boxman runs DHCP on."""
        return self._network_names(self._hands_out_addresses)

    def _isolated_network_names(self) -> set[str]:
        """The full names of the project's ``mode: isolated`` networks: the
        host has no address on any of them, so it reaches no guest there."""
        return self._network_names(
            lambda info: (info or {}).get('mode') == 'isolated')

    def _adapter_network(self, cluster_name: str, adapter: dict | None,
                         names: set[str]) -> str | None:
        """
        The full name of the network an adapter of a VM of *cluster_name*
        is on, when it is one of *names*; None otherwise. A shared bridge or
        another project's network (``is_global``) is none of the project's
        networks.
        """
        source = (adapter or {}).get('network_source')
        if not source:
            return None
        if source in names:
            # resolved already: provisioning resolves an adapter in place
            return source
        if (adapter.get('is_global')
                or shared_bridges.is_shared_bridge(
                    source, (self.config or {}).get('shared_networks'))):
            return None
        try:
            full_name = self.full_network_name(
                project_config=self.config, cluster_name=cluster_name,
                network_name=source)
        except ValueError:
            return None
        return full_name if full_name in names else None

    def _isolated_adapter_networks(self, cluster_name: str,
                                   vm_info: dict[str, Any] | None
                                   ) -> tuple[set[str], bool]:
        """
        The ``mode: isolated`` networks a VM has an adapter on, by full name,
        and whether every one of its adapters is on one of them. Such a VM
        has no adapter the host can reach: no lease, no ARP entry, no
        address boxman could ssh to. A VM with no adapter is not one.
        """
        adapters = (vm_info or {}).get('network_adapters') or []
        isolated = self._isolated_network_names() if adapters else set()
        if not isolated:
            return set(), False
        on = [self._adapter_network(cluster_name, adapter, isolated)
              for adapter in adapters]
        return {name for name in on if name}, all(on)

    def _no_route_from_the_host(self, cluster_name: str,
                                vm_info: dict[str, Any] | None) -> bool:
        """Whether every adapter of a VM is on a ``mode: isolated`` network
        (:meth:`_isolated_adapter_networks`): boxman neither waits for its
        address nor adds its key, and ``ssh_config`` has no entry for it."""
        return self._isolated_adapter_networks(cluster_name, vm_info)[1]

    def _vms_with_no_route_from_the_host(self) -> set[str]:
        """The full names of the VMs :meth:`_no_route_from_the_host` holds
        for."""
        config = self.config or {}
        if ('project' not in config or not config.get('clusters')
                or not self._isolated_network_names()):
            return set()
        prefix = f'bprj__{config["project"]}__bprj'
        return {f"{prefix}_{cluster_name}_{vm_name}"
                for cluster_name, cluster in self._vm_clusters.items()
                for vm_name, vm_info in (cluster.get('vms') or {}).items()
                if self._no_route_from_the_host(cluster_name, vm_info)}

    def _ssh_network(self, cluster_name: str,
                     vm_info: dict[str, Any] | None) -> str | None:
        """
        The network boxman reaches a VM through, by its full name: of the
        VM's adapters, in their order, the first on a network boxman runs
        DHCP on. None when it has no such adapter.
        """
        adapters = (vm_info or {}).get('network_adapters') or []
        dhcp_networks = self._dhcp_network_names() if adapters else set()
        if not dhcp_networks:
            return None
        for adapter in adapters:
            full_name = self._adapter_network(cluster_name, adapter,
                                              dhcp_networks)
            if full_name is not None:
                return full_name
        return None

    def vm_ssh_address(self, cluster_name: str,
                       vm_info: dict[str, Any] | None, full_vm_name: str,
                       reported: dict[str, str] | None = None) -> str | None:
        """
        The address boxman reaches a VM at, or None while it has none: the
        one choice of every step that needs "the VM's address" -- the wait
        for addresses, the ssh config, the key copy, the connection summary.

        A VM with a NIC on a network boxman runs DHCP on is reached through
        that NIC (:meth:`_ssh_network`), and only that NIC's address counts:
        the session finds the NIC by its MAC, in a lease, in the ARP table
        or from the guest agent. An address on another NIC does not stand in
        for it. A NIC with a fixed address is up at boot, before the DHCP
        lease of the management NIC exists; taking "the first address
        reported" then gave ssh an address the host cannot reach.

        Any other VM is reached at the first address the session reports,
        as before. A VM whose every adapter is on a ``mode: isolated``
        network has none: whatever address its guest agent reports, the host
        has no route to it (:meth:`_no_route_from_the_host`). Nor is an
        address on a NIC of a VM on such a network ever the one: the session
        passes those NICs over, by MAC.

        Args:
            reported: what the session's ``get_vm_ip_addresses`` gave for
                the VM, when the caller has asked already.
        """
        isolated, only_isolated = self._isolated_adapter_networks(
            cluster_name, vm_info)
        if only_isolated:
            return None
        session = self.session_for_cluster(cluster_name)
        network = self._ssh_network(cluster_name, vm_info)
        # asked only of a VM on an isolated network, so any other is asked
        # as before
        passing_over = {'skip_networks': sorted(isolated)} if isolated else {}
        if network is not None:
            reported = session.get_vm_ip_addresses(
                full_vm_name, network=network, **passing_over)
        elif isolated or reported is None:
            # what the caller was given counted every NIC
            reported = session.get_vm_ip_addresses(
                full_vm_name, **passing_over)
        return next(iter(reported.values()), None)

    def _vm_named(self, full_vm_name: str) -> tuple[str, dict[str, Any]] | None:
        """The cluster and the config of the VM with this full name, or None
        when the config has no such VM."""
        config = self.config or {}
        if 'project' not in config or not config.get('clusters'):
            return None
        prefix = f'bprj__{config["project"]}__bprj'
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                if f"{prefix}_{cluster_name}_{vm_name}" == full_vm_name:
                    return cluster_name, vm_info or {}
        return None

    def _has_its_address(self, full_vm_name: str) -> bool:
        """Whether a VM has the address boxman reaches it at
        (:meth:`vm_ssh_address`). A VM the config does not have is asked for
        any address, as before."""
        found = self._vm_named(full_vm_name)
        if found is None:
            return bool(self.session_for_vm(full_vm_name).get_vm_ip_addresses(
                full_vm_name))
        cluster_name, vm_info = found
        return self.vm_ssh_address(
            cluster_name, vm_info, full_vm_name) is not None

    def wait_for_vm_ips(self, vm_names: list[str], max_wait: int = 300) -> bool:
        """
        Wait until every named VM has the address boxman reaches it at, or
        *max_wait* passes.

        Which address that is, is :meth:`vm_ssh_address`'s choice: for a VM
        with a NIC on a network boxman runs DHCP on, that NIC's address, and
        an address on another NIC does not end the wait.

        A VM that stops running meanwhile has no lease coming, so it is
        reported and no longer waited for: an ISO-boot guest left off by its
        installer's reboot (G2) used to cost the whole timeout. Stopping is
        not an error in itself -- a guest may power itself off by design, as
        the proxmox box's unattended install does. A VM that stops after it
        got its address is reported too. An address once seen counts: a VM
        still running is not asked again, even if a reboot hides it for a
        while.

        A VM whose every adapter is on a ``mode: isolated`` network is not
        waited for at all: the host has no route to it, so no address it
        could get would end the wait (:meth:`_no_route_from_the_host`).

        Returns:
            True if they all got one and none stopped.
        """
        no_route = self._vms_with_no_route_from_the_host()
        if no_route & set(vm_names):
            self.logger.info(
                f"not waiting for the IP addresses of "
                f"{', '.join(sorted(no_route & set(vm_names)))}: every "
                f"adapter of theirs is on a mode: isolated network, which "
                f"the host has no address on")
            vm_names = [name for name in vm_names if name not in no_route]
        if not vm_names:
            return True

        self.logger.info("waiting for VMs to get IP addresses...")
        pending = list(vm_names)
        stopped: list[str] = []
        wait_time = 1
        total_waited = 0
        while True:
            # None when the states cannot be read: then every VM is waited
            # for, as before this asked
            states = self._vm_states_if_known()
            for name in vm_names if states is not None else []:
                state = states.get(name, 'not defined')
                if name in stopped or state not in self._NOT_RUNNING_STATES:
                    continue
                if name in pending:
                    self.logger.warning(
                        f"vm {name} stopped running ({state}) while boxman "
                        f"waited for its IP address; no longer waiting for it")
                    pending.remove(name)
                else:
                    self.logger.warning(
                        f"vm {name} stopped running ({state}) after it got "
                        f"its IP address, while boxman waited for the others")
                stopped.append(name)
            pending = [name for name in pending
                       if not self._has_its_address(name)]
            if not pending:
                break
            if total_waited >= max_wait:
                self.logger.warning(
                    f"not every VM had an IP address after {max_wait}s; the "
                    f"ssh config may be incomplete")
                return False
            time.sleep(wait_time)
            total_waited += wait_time
            wait_time = min(wait_time * 2, 60)

        if not stopped:
            self.logger.info(
                f"all VMs have IP addresses (waited {total_waited}s)")
            return True
        if len(stopped) < len(vm_names):
            self.logger.info(
                f"the VMs still running have IP addresses (waited "
                f"{total_waited}s)")
        return False

    def _define_network(self,
                        session,
                        label: str,
                        full_name: str,
                        network_info: dict[str, Any],
                        workdir: str) -> str:
        """
        Define a network, turning a conflict into a result instead of a crash.

        ``define_network`` starts with ``check_network_exists()``, which raises
        when the cache already holds an entry with this name, bridge or
        address. That is the right guard when two projects collide, but it
        raises before the try inside ``define_network``, so left alone it
        reaches the CLI as a traceback.

        *session* is the session of the cluster the network is declared in.
        """
        try:
            ok = session.define_network(
                name=full_name, info=network_info, workdir=workdir)
        except (ConfigError, RuntimeError) as exc:
            self.logger.error(f"network {label}: could not be defined: {exc}")
            return 'failed'
        return 'created' if ok else 'failed'

    def _forget_cached_network(self, full_name: str) -> None:
        """
        Drop a network's entry from the projects cache.

        Needed before redefining it: ``check_network_exists()`` walks every
        cached project *including this one*, so a network's own leftover entry
        counts as a conflict with itself -- same name, same address -- and the
        redefine raises instead of running.
        """
        try:
            if self.cache.unregister_network(self.config['project'], full_name):
                self.logger.debug(f"removed {full_name} from the projects cache")
        except (KeyError, OSError, ValueError) as exc:
            # not fatal on its own, but the redefine that follows will fail on
            # the stale entry, so say why
            self.logger.warning(
                f"could not drop {full_name} from the projects cache: {exc}")

    @staticmethod
    def _teardown_info(plan: dict[str, Any],
                       network_info: dict[str, Any]) -> dict[str, Any]:
        """
        Describe the network **as it is now**, for the removal step.

        The iptables rules to withdraw are the ones that were installed for the
        current definition, so they follow its forward mode, bridge and subnet
        -- not the ones being defined in its place. Handing ``remove_network``
        the new configuration would, on a ``nat`` -> ``route`` change, try to
        withdraw route rules that were never added and leave the nat rules
        behind.

        No dhcp block is carried over: nothing in the teardown reads it, and
        reservations validated against the new subnet would be rejected when
        paired with the old address.
        """
        actual = plan.get('actual') or {}
        if not actual.get('mode'):
            return network_info

        info: dict[str, Any] = {'mode': actual['mode']}

        if actual.get('bridge_name'):
            info['bridge'] = {'name': actual['bridge_name']}
        if actual.get('ip_address'):
            info['ip'] = {'address': actual['ip_address']}
            if actual.get('netmask'):
                info['ip']['netmask'] = actual['netmask']

        return info

    def _recreate_network(self,
                          session,
                          cluster: dict[str, Any],
                          network_name: str,
                          full_name: str,
                          network_info: dict[str, Any],
                          plan: dict[str, Any],
                          dry_run: bool,
                          allow_recreate: bool,
                          auto_accept: bool) -> str:
        """
        Destroy and redefine one network, then reconnect its guests.

        Split out of :meth:`reconcile_networks` because the disruptive path is
        where all the caveats live and it deserves to be read on its own.
        *session* is the session of *cluster*, the network's.
        """
        attached = plan.get('attached_vms', [])
        attached_text = ', '.join(attached) if attached else 'none'

        if not allow_recreate:
            self.logger.warning(
                f"network {network_name}: the changes above need the network "
                f"to be destroyed and defined again, which libvirt cannot do "
                f"in place. Re-run with --recreate-networks to apply them "
                f"(attached VMs that would be restarted: {attached_text})")
            return 'skipped'

        if dry_run:
            self.logger.status(
                f"[dry-run] would recreate network {network_name} and "
                f"reconnect: {attached_text}")
            return 'skipped'

        if not auto_accept:
            print(f"\nNetwork '{network_name}' has to be destroyed and "
                  f"redefined to apply:")
            for change in plan['structural']:
                print(f"  - {change}")
            print("\nThe libvirt network will be deleted and recreated. These "
                  f"VMs lose their network link and will be reconnected, by "
                  f"a reboot if their machine type cannot hot-plug: "
                  f"{attached_text}\n")
            try:
                answer = input(
                    f"Type '{network_name}' to proceed: ").strip()
            except EOFError:
                # nothing is attached to stdin (a cron run, a pipeline): treat
                # that as a no rather than a traceback
                print("No input available, aborted.")
                return 'skipped'
            if answer != network_name:
                print("Aborted.")
                return 'skipped'

        self.logger.info(f"network {network_name}: removing")
        removed = True
        try:
            removed = session.remove_network(
                name=full_name, info=self._teardown_info(plan, network_info))
        except RuntimeError as exc:
            # remove_network destroys and undefines before it touches iptables,
            # so the network is already gone: say what was left behind rather
            # than aborting half way
            self.logger.warning(
                f"network {network_name}: removed, but its firewall rules "
                f"could not be cleaned up: {exc}")

        if not removed:
            # destroy or undefine failed, so the network is still there.
            # Redefining on top of it would fail confusingly
            self.logger.error(
                f"network {network_name}: could not be removed, leaving it "
                f"as it is rather than defining on top of it")
            return 'failed'

        # the cache still lists the network we just removed, and
        # check_network_exists() would count that as a conflict with itself
        self._forget_cached_network(full_name)

        self.logger.info(f"network {network_name}: defining again")
        definition_info = network_info
        replacement_bridge = plan.get('replacement_bridge_name')
        if replacement_bridge:
            # This is an execution-time reservation, not a config pin. The
            # next reconcile still treats the bridge as auto-assigned and reads
            # its actual name from libvirt.
            definition_info = dict(network_info)
            configured_bridge = network_info.get('bridge')
            definition_info['bridge'] = {
                **(configured_bridge if isinstance(configured_bridge, dict)
                   else {}),
                'name': replacement_bridge,
            }
        if self._define_network(
                session, label=network_name, full_name=full_name,
                network_info=definition_info,
                workdir=cluster['workdir']) == 'failed':
            self.logger.error(
                f"network {network_name}: could not be defined again. The "
                f"attached VMs are left disconnected: {attached_text}")
            return 'failed'

        reattach_failed = []
        for domain in attached:
            outcome = session.reattach_domain_network(domain, full_name)
            if outcome == 'failed':
                reattach_failed.append(domain)
                # remembered so the post-recreate IP wait does not sit on a
                # guest we already know is not coming back on its own
                if not hasattr(self, '_reattach_failed_vms'):
                    self._reattach_failed_vms = set()
                self._reattach_failed_vms.add(domain)
                self.logger.error(
                    f"{domain}: could not be reconnected to {network_name}, "
                    f"start it by hand")

        if reattach_failed:
            # the network is back but not every guest is, and saying
            # 'recreated' would paper over a VM that is still down
            return 'partial'

        return 'recreated'

    def destroy_networks(self) -> dict:
        """
        Destroy the networks specified in the cluster configuration (parallel).

        Returns:
            The ``failures`` dict from :meth:`_run_parallel`, empty when
            every network was removed.
        """
        def _destroy(cluster_name, cluster, network_name, network_info):
            _network_name = self.full_network_name(
                project_config=self.config,
                cluster_name=cluster_name,
                network_name=network_name
            )
            removed = self.session_for_cluster(cluster_name).remove_network(
                name=_network_name,
                info=network_info
            )
            if not removed:
                # Swallowing this used to log "removed network …" and delete
                # the XML while the network was still defined, so an orphaned
                # libvirt network looked like a clean teardown. Raising lands
                # it in _run_parallel's failure dict, which now gates the
                # cache unregistration and the workspace removal.
                raise NetworkError(
                    f"failed to remove network {_network_name}: it is still "
                    f"defined. Keeping {_network_name}_net_define.xml so the "
                    f"teardown can be retried.")
            self.logger.info(f"removed network {_network_name} in {cluster['workdir']}")
            xml_path = os.path.expanduser(
                os.path.join(cluster['workdir'], f'{_network_name}_net_define.xml'))
            if os.path.isfile(xml_path):
                os.remove(xml_path)
                self.logger.info(f"removed network XML {xml_path}")

        processes = [
            (f"{cluster_name}/{network_name}", _destroy,
             (cluster_name, cluster, network_name, network_info))
            for cluster_name, cluster in self._vm_clusters.items()
            for network_name, network_info in (cluster.get('networks') or {}).items()
        ]
        _results, failures = self._run_parallel(
            processes, op_label='destroy network')
        return failures
