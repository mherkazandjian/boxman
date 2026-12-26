"""VM lifecycle and update flows for BoxmanManager."""

import contextlib
import dataclasses
import logging
import os
import time
from multiprocessing import Queue
from typing import Any

from boxman import log
from boxman.config_cache import teardown_locator_dir
from boxman.exceptions import (
    BoxmanError,
    CloneSanitizerError,
    ConfigError,
    DiskPathOccupiedError,
    DomainExistsError,
    InstallRefusedError,
    PartialInstallError,
    ProvisionError,
    SSHAccessError,
)
from boxman.guest_identity import (
    CLONE_DEGRADATIONS_KEY,
    CLONE_GUEST_HOSTNAME_KEY,
    CLONE_WARNINGS_KEY,
    IDENTITY_POLICIES,
    CloneDegradation,
)
from boxman.loggers.logger import suppressed
from boxman.manager_parts.images import ImagesMixin
from boxman.providers import primary_provider_type, provider_spec
from boxman.providers.libvirt.commands import VirshCommand
from boxman.providers.libvirt.disk import disk_path_for
from boxman.providers.libvirt.disk_cleanup import (
    RECORDS_NONE,
    RECORDS_PRESENT,
    RECORDS_UNKNOWN,
    RECORDS_UNREADABLE,
    StorageInventory,
    boot_family_candidates,
    load_teardown_inventory,
    memory_image_candidates,
    memory_image_name,
    read_teardown_locator,
    remove_vm_storage,
    save_teardown_inventory,
    save_teardown_locator,
    snapshot_only_overlays,
    teardown_inventory_path,
    teardown_locator_path,
)
from boxman.providers.libvirt.disk_ownership import (
    DiskRecord,
    disk_logical_name,
    read_disk_records,
)
from boxman.providers.libvirt.storage_pools import (
    ensure_pool_on,
    set_autostart,
    workdir_pool_name,
)
from boxman.providers.libvirt.virsh_parse import LOCAL_SOURCE_TYPES
from boxman.utils.fs_safety import entry_exists, file_identities
from boxman.utils.hostnames import hostname_problem


def _clone_with_retry(provider, cluster, vm_info, new_vm_name,
                      max_retries: int = 5) -> list:
    """
    Clone one VM, retrying transient (e.g. storage-pool-busy) failures.

    Module-level — not a method or closure — so it stays picklable as a
    ``multiprocessing.Process`` target. Shared by
    :meth:`BoxmanManager.clone_vms` and
    :meth:`BoxmanManager._clone_and_configure_new_vms`.

    Returns the :class:`CloneDegradation` records for this clone, which
    ``_run_parallel`` carries back to the parent on its result queue. Without
    that return they would stay in the child process and the run could not
    close with a summary — the warning emitted here scrolls away behind
    everything provisioning does next.
    """
    for attempt in range(1, max_retries + 1):
        last_attempt = attempt == max_retries
        degradations: list = []
        warnings: list[str] = []
        attempt_info = vm_info.copy()
        attempt_info[CLONE_DEGRADATIONS_KEY] = degradations
        attempt_info[CLONE_WARNINGS_KEY] = warnings
        # Suppress error-level logs on all retryable attempts so that
        # transient pool-busy failures don't appear as errors; only the
        # final attempt logs errors normally. suppressed() restores the
        # prior level (not a hardcoded DEBUG) so -v/-vv survives retries.
        _cm = (contextlib.nullcontext() if last_attempt
               else suppressed(logging.CRITICAL))
        try:
            with _cm:
                src_vm_name = vm_info.get('base_image') or cluster.get('base_image')
                if not src_vm_name and not ImagesMixin._is_diskless_boot(vm_info):
                    raise ValueError(
                        f"no base_image for VM '{new_vm_name}': "
                        f"set base_image at the cluster or VM level"
                    )
                provider.clone_vm(
                    src_vm_name=src_vm_name,
                    new_vm_name=new_vm_name,
                    info=attempt_info,
                    workdir=cluster['workdir']
                )
            # A successful auto-policy clone never reaches a later,
            # unsuppressed retry. Re-emit only its degradation notice after
            # leaving the suppression context so duplicate identity is never
            # silent while transient attempt noise remains hidden.
            for message in warnings:
                log.warning(message)
            for degradation in degradations:
                log.warning(degradation.message)
            return degradations
        except (CloneSanitizerError, ConfigError, DiskPathOccupiedError,
                DomainExistsError, InstallRefusedError, PartialInstallError):
            # Required sanitizer and invalid-policy failures are permanent.
            # Retrying would either repeat the same inspection or run into an
            # unsafe clone whose cleanup already failed. So is a boot disk
            # path held by something this run did not make (#215): it is
            # still there on the next attempt. And so is a domain name that
            # is taken, whether before virt-install ran or by the domain a
            # failed virt-install left defined. And so is a direct-install
            # VM refused before anything was made for it, an install ISO
            # that is not there among them (#294): the configuration has to
            # change first.
            raise
        except Exception:
            if not last_attempt:
                delay = attempt * 2
                log.warning(
                    f"clone {new_vm_name} failed (attempt {attempt}/{max_retries}), "
                    f"retrying in {delay}s"
                )
                time.sleep(delay)
            else:
                raise


class VMsMixin:

    ### end networks define / remove / destroy
    ### vms define / remove / destroy
    def _ensure_libvirt_storage_pool(self, workdir: str,
                                     cluster_name: str) -> str | None:
        """
        See to an active storage pool on *cluster_name*'s *workdir* before
        its VMs are cloned there, and return its name: ``None`` when there
        is none, the reason in a warning.

        virt-install and virt-clone define a pool on a directory they are
        handed when none is on it, and clones into one directory started
        together race to: all but the first fail with "pool already
        exists". One on it here, before they start, leaves them nothing to
        define. Without one the clones go on as before, and the retry in
        :func:`_clone_with_retry` absorbs the race.

        The pool is found by its target, never by its name
        (:func:`ensure_pool_on`): any pool on the workdir is used, whatever
        it is called -- boxman's, an older boxman's ``<basename>``,
        virt-install's ``<basename>-<n>`` -- and started if it is not
        active. Another project's ``cluster_1`` on its own directory is
        never taken for this one, as it was when the pool was looked up by
        the workdir's basename: virt-install then defined a
        ``cluster_1-<n>`` on the workdir, which leaked (#277). With none on
        it, one named
        :func:`workdir_pool_name` is defined, started and set to start with
        the host; with that name taken on another directory, the first free
        ``<name>_<n>``. Several clusters sharing a workdir share its pool:
        the first to get here names it. One of boxman's own (a ``bprj__``
        name) is set to start with the host if it does not
        (:func:`set_autostart`): its ``pool-start`` failed when it was
        defined, say.

        The workdir is made here, by the user boxman runs as, like the files
        boxman writes into it -- not by ``pool-build``, which made it as
        root under ``use_sudo``.

        Uses *cluster_name*'s own libvirt session for the virsh connection so a
        compose-primary mixed project (where the default ``self.provider`` is
        the docker-compose session) still targets the configured libvirt
        URI/runtime instead of silently falling back to local qemu:///system.

        Raises:
            ProvisionError: the workdir is missing and cannot be made.
        """
        workdir = os.path.abspath(os.path.expanduser(workdir))
        try:
            os.makedirs(workdir, exist_ok=True)
        except OSError as exc:
            raise ProvisionError(
                f"could not create the workdir {workdir} of cluster "
                f"'{cluster_name}': {exc}") from exc
        virsh = VirshCommand(self.session_for_cluster(cluster_name).provider_config)
        pool = ensure_pool_on(
            virsh, workdir,
            workdir_pool_name(self.config['project'], cluster_name))
        if pool is None:
            self.logger.warning(
                f"no storage pool on the workdir {workdir}: virt-install and "
                f"virt-clone define one there themselves, and clones started "
                f"together may race to define it (each is retried)")
            return None
        if pool.startswith("bprj__"):
            set_autostart(virsh, pool, workdir)
        self.logger.info(f"storage pool '{pool}' is on {workdir}")
        return pool

    def clone_vms(self) -> None:
        """
        Clone the VMs defined in the configuration.

        The following is done for every vm in every cluster

            - remove the vm
            - clone the vm
        """
        def vm_clone_tasks():
            prj_name = f'bprj__{self.config["project"]}__bprj'
            for cluster_name, cluster in self._vm_clusters.items():
                for vm_name, vm_info in cluster['vms'].items():
                    vm_info = vm_info.copy()
                    vm_info[CLONE_GUEST_HOSTNAME_KEY] = self.guest_hostname(
                        vm_name, vm_info)
                    new_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
                    yield cluster_name, cluster, vm_info, new_vm_name

        # Pre-define storage pools for all cluster workdirs before parallel
        # cloning. virt-clone tries to auto-define a pool for the target
        # directory; doing it here sequentially prevents the race condition
        # where N parallel processes all try to define the same pool at once.
        seen_workdirs: set = set()
        for cluster_name, cluster in self._vm_clusters.items():
            workdir = os.path.abspath(os.path.expanduser(cluster['workdir']))
            if workdir not in seen_workdirs:
                seen_workdirs.add(workdir)
                self._ensure_libvirt_storage_pool(workdir, cluster_name)

        # resolve isos/cdroms/networks in place so both the clone subprocesses
        # and the later configure/start step see the resolved values
        self._resolve_iso_config()
        cloned = False
        try:
            # the answer ISO of an unattended Windows install, which
            # virt-install attaches with the rest
            self.build_answer_media()
            self._clone_all(vm_clone_tasks)
            cloned = True
        finally:
            if not cloned:
                # a VM whose create failed keeps no password ISO behind
                self.discard_unused_answer_media()

    def _clone_all(self, vm_clone_tasks) -> None:
        """:meth:`clone_vms`'s clone step, raising if any clone failed.

        Each VM is cloned by its own cluster's session: on a project whose
        ``provider:`` section names docker-compose first, the default
        session is the docker-compose one, which clones nothing.
        """
        clone_tasks = [
            (self.session_for_cluster(cluster_name), cluster, vm_info,
             new_vm_name)
            for cluster_name, cluster, vm_info, new_vm_name
            in vm_clone_tasks()
        ]
        # Abort provision if any clone worker fails. Without this check, the
        # subsequent configure / start / wait-for-IP steps all spam errors
        # against VMs that were never defined, and the wait-for-IP loop in
        # particular looks like a hang. Goes through the shared helper so the
        # fan-out is bounded (one process per VM does not scale to a large
        # cluster) and killed workers are reported, not just non-zero exits.
        # Collected as each clone's result is drained rather than from the
        # returned dict: a batch where one clone failed and another degraded,
        # or one interrupted while other clones are still running, still has
        # the degradations that came back in hand when provision() reports.
        _results, failures = self._run_parallel(
            [(new_vm_name, _clone_with_retry,
              (session, cluster, vm_info, new_vm_name))
             for session, cluster, vm_info, new_vm_name in clone_tasks],
            op_label='clone vm',
            on_result=self._collect_clone_result)
        if failures:
            names = ', '.join(sorted(failures))
            raise ProvisionError(
                f"clone failed for {len(failures)} VM(s) ({names}); aborting "
                f"provision. See the preceding clone or guest-sanitizer log "
                f"for the underlying cause and remediation.")

    @staticmethod
    def declared_hostname(vm_info: dict[str, Any]):
        """The VM's ``hostname:``, with an explicit null read as absent."""
        return vm_info.get('hostname')

    def guest_hostname(self, vm_name: str,
                       vm_info: dict[str, Any]) -> str | None:
        """The name a clone's guest should carry, or None when there is none.

        ``hostname:`` when declared, otherwise the VM key -- the same fallback
        the ssh alias uses, so the alias and the guest's own name agree. A key
        that is not a valid hostname (``my_vm``) yields None: it makes a fine
        ssh alias but not a guest name, and :meth:`validate_clone_identity_config`
        has already warned or refused according to the policy. A declared
        value is returned as-is; validation refused a bad one before this runs.
        """
        declared = self.declared_hostname(vm_info)
        if declared is not None:
            return declared
        return vm_name if hostname_problem(vm_name) is None else None

    def validate_clone_identity_config(self) -> None:
        """Refuse bad clone-identity settings before anything is created.

        Checks the ``clone_*`` policy values and the guest hostname of every
        cloned VM. Both would otherwise surface only inside a clone worker,
        after networks and templates exist -- and a bad hostname would reach
        the guest's /etc/hosts. Direct-boot (ISO/PXE) VMs are skipped: they
        are installed, not cloned, so none of this applies to them.

        A VM *key* that is not a valid hostname is only an error under
        ``clone_hostname: required``. Under ``auto`` it is a warning and the
        guest keeps its template's name, so a config that works today does
        not start failing because its keys use underscores.

        Raises:
            ConfigError: naming every offending VM at once.
        """
        bad = []
        choices = ', '.join(sorted(IDENTITY_POLICIES))
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            for vm_name, vm_info in ((cluster or {}).get('vms') or {}).items():
                vm_info = vm_info or {}
                boot_order = vm_info.get('boot_order') or ['hd']
                if boot_order[0] in ('cdrom', 'network'):
                    continue
                loc = f"{cluster_name}.vms.{vm_name}"

                for key in ('clone_machine_id', 'clone_ssh_host_keys',
                            'clone_hostname'):
                    policy = vm_info.get(key, 'auto')
                    if (not isinstance(policy, str)
                            or policy not in IDENTITY_POLICIES):
                        bad.append(
                            f"{loc}.{key} must be one of {choices}, "
                            f"got {policy!r}")

                if self.is_windows(vm_info):
                    # the identity pass is off for Windows (and `required`
                    # refused by validate_guest_os_config), so its Linux
                    # hostname rule has nothing to check
                    continue
                policy = vm_info.get('clone_hostname', 'auto')
                declared = self.declared_hostname(vm_info)
                if declared is not None:
                    problem = hostname_problem(declared)
                    if problem is not None:
                        bad.append(f"{loc}.hostname {problem}")
                elif policy != 'off':
                    problem = hostname_problem(vm_name)
                    if problem is None:
                        continue
                    if policy == 'required':
                        bad.append(
                            f"{loc} has no hostname:, and its key {problem}; "
                            f"clone_hostname=required needs a valid name")
                    else:
                        self.logger.warning(
                            f"{loc} has no hostname:, and its key {problem}, "
                            f"so the guest keeps its template's name; declare "
                            f"hostname: to name it")
        if bad:
            raise ConfigError(
                "invalid clone identity configuration: " + "; ".join(bad))

    def collect_clone_degradations(self, results) -> None:
        """Accumulate the degradation records clone workers returned.

        *results* is ``_run_parallel``'s results dict: one entry per clone,
        holding whatever :func:`_clone_with_retry` returned in that child.
        """
        collected = getattr(self, '_clone_degradations', None)
        if collected is None:
            collected = []
            self._clone_degradations = collected
        for payload in (results or {}).values():
            if isinstance(payload, list):
                collected.extend(
                    record for record in payload
                    if isinstance(record, CloneDegradation))

    def _collect_clone_result(self, label: str, payload) -> None:
        """``_run_parallel`` callback: collect one clone's records on arrival."""
        self.collect_clone_degradations({label: payload})

    def report_clone_degradations(self) -> None:
        """Close the run with one line per clone that may have kept template identity.

        The per-clone warning is emitted where the clone happens, which on a
        project of any size is thousands of lines before the prompt comes
        back. A clone silently wearing its template's identity is exactly the
        thing not to leave to a scrollback search, so it is repeated here,
        once, at the end.

        Accumulated records are cleared, so a long-lived manager reporting
        twice does not print the same clone twice.
        """
        records = getattr(self, '_clone_degradations', None)
        if not records:
            return
        self._clone_degradations = []

        # "may have": the pass is not atomic, so a failure can land after some
        # of a clone's properties were already reset
        self.logger.warning(
            f"{len(records)} VM(s) may have kept identity from their template; "
            f"the offline identity pass did not complete:")
        for record in sorted(records, key=lambda item: item.vm):
            self.logger.warning(f"  {record.summary_line()}")
        self.logger.warning(
            "set the matching clone_* policy to 'required' to fail the clone "
            "instead of inheriting, or fix what stopped virt-sysprep on the "
            "hypervisor; the cause of each is logged beside its clone above.")

    ### end vms define / remove / destroy
    def _configure_and_start_vm(
        self, cluster_name: str, cluster: dict[str, Any], vm_name: str, vm_info: dict[str, Any]
    ) -> None:
        """
        Configure and start a single VM: cpu/mem, network interfaces, disks, then start.

        Designed to be called in a separate process per VM after cloning is done.

        Every step below returns a bool. They used to be logged at warning
        level and dropped, so a VM whose disks, NICs and start command all
        failed still reported success and the command exited 0 (#164 X3).
        Each failure is now collected and raised once at the end: the
        remaining steps are still attempted, so the operator sees
        everything that is wrong in one run rather than one thing per
        retry, and the VM is still started if it can be.

        Raises:
            ProvisionError: if any configuration step or the start failed.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
        vm_info = vm_info.copy()
        problems: list[str] = []

        # cpu / memory
        cpus = vm_info.get('cpus')
        memory = vm_info.get('memory')
        max_vcpus = vm_info.get('max_vcpus')
        max_memory = vm_info.get('max_memory')
        if cpus or memory:
            self.logger.info(f"configuring cpu and memory for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_cpu_memory(
                vm_name=full_vm_name, cpus=cpus, memory_mb=memory,
                max_vcpus=max_vcpus, max_memory_mb=max_memory
            )
            if success:
                self.logger.info(f"successfully configured cpu and memory for vm {vm_name}")
            else:
                self.logger.error(f"failed to configure cpu and memory for vm {vm_name}")
                problems.append('cpu/memory')
        else:
            self.logger.warning(f"no cpu or memory configuration for vm {vm_name}, skipping")

        # memballoon (virtio-balloon: free-page reporting, autodeflate, stats)
        memballoon = vm_info.get('memballoon')
        if memballoon:
            self.logger.info(f"configuring memballoon for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_memballoon(
                vm_name=full_vm_name, memballoon=memballoon
            )
            if success:
                self.logger.info(f"successfully configured memballoon for vm {vm_name}")
            else:
                self.logger.error(f"failed to configure memballoon for vm {vm_name}")
                problems.append('memballoon')

        # network interfaces
        if 'network_adapters' not in vm_info:
            self.logger.warning(f"no network adapters defined for vm {vm_name}, skipping")
        else:
            for adapter in vm_info['network_adapters']:
                self.resolve_adapter_network(adapter, cluster_name)

            self.logger.info(f"configuring network interfaces for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_network_interfaces(
                vm_name=full_vm_name,
                network_adapters=vm_info['network_adapters']
            )
            if success:
                self.logger.info(f"network interfaces configured for vm {vm_name}")
            else:
                self.logger.error(f"some network interfaces could not be configured for vm {vm_name}")
                problems.append('network interfaces')

        # disks
        workdir = cluster.get('workdir', '.')
        if 'disks' not in vm_info or not vm_info['disks']:
            self.logger.warning(f"no disks defined for vm {vm_name}, skipping")
        else:
            self.logger.info(f"configuring disks for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_disks(
                vm_name=full_vm_name,
                disks=vm_info['disks'],
                workdir=workdir,
                disk_prefix=full_vm_name
            )
            if success:
                self.logger.info(f"all disks configured for vm {vm_name}")
            else:
                self.logger.error(f"some disks could not be configured for vm {vm_name}")
                problems.append('disks')

        # shared folders (must be before start for virtiofs memfd backing)
        if vm_info.get('shared_folders'):
            self.logger.info(f"configuring shared folders for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_shared_folders(
                vm_name=full_vm_name,
                shared_folders=vm_info['shared_folders']
            )
            if success:
                self.logger.info(f"shared folders configured for vm {vm_name}")
            else:
                self.logger.error(f"some shared folders could not be configured for vm {vm_name}")
                problems.append('shared folders')

        # cdroms — an ISO-boot VM got every one of them from virt-install at
        # create time (IsoBootVM), so that its installer sees them on its
        # first boot; attaching them here again would duplicate the drives
        extra_cdroms = ([] if vm_info.get('_resolved_iso_path')
                        else vm_info.get('cdroms') or [])
        if extra_cdroms:
            self.logger.info(f"configuring CDROMs for vm {vm_name}")
            success = self.session_for_cluster(cluster_name).configure_vm_cdroms(
                vm_name=full_vm_name,
                cdroms=extra_cdroms
            )
            if success:
                self.logger.info(f"CDROMs configured for vm {vm_name}")
            else:
                self.logger.error(f"some CDROMs could not be configured for vm {vm_name}")
                problems.append('cdroms')

        # start
        self.logger.info(f"starting vm {full_vm_name}")
        success = self.session_for_cluster(cluster_name).start_vm(full_vm_name)
        if success:
            self.logger.info(f"successfully started the vm {full_vm_name}")
        else:
            self.logger.error(f"failed to start the vm {full_vm_name}")
            problems.append('start')

        if problems:
            raise ProvisionError(
                f"vm {full_vm_name} was not fully brought up "
                f"({', '.join(problems)} failed) — see the preceding "
                f"per-step errors for the cause.")

    #: the command that declares an install done (``boxman control
    #: finish-install``), named by every line that says media stay
    FINISH_INSTALL = "boxman control finish-install --vms {vm}"

    def eject_install_media(self, full_vm_names=None,
                            dry_run: bool = False,
                            declared_done: bool = False,
                            outcomes: dict | None = None) -> list[str]:
        """
        Eject the install-only media of every VM whose install is done (G7).

        Asked of every VM that declares ``install_only`` cdroms, on every
        ``provision``, ``up`` and ``update``: boxman does not wait for an
        install, so the run that starts one has usually ended before it is
        done, and a later run is where its media go. A VM whose install is
        not known to be done keeps them, with one line saying why -- the
        same line mid-install and for a guest that runs no agent, which is
        why it names ``boxman control finish-install``.

        Args:
            full_vm_names: restrict to these domains; None for every VM.
            dry_run: report what would be ejected, eject nothing.
            declared_done: the user declared the install done
                (:meth:`finish_install`): eject without asking the agent,
                and say so for a VM that has nothing left to eject.
            outcomes: filled with each VM's
                :class:`~boxman.providers.libvirt.install_media.InstallMediaOutcome`,
                by full name, for a caller that acts on them.

        Returns:
            One line per VM whose media could not be ejected, or whose
            drives could not be read; empty when nothing went wrong. A VM
            still installing is not a problem.
        """
        problems: list[str] = []
        prj_name = f'bprj__{self.config["project"]}__bprj'
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full_vm_names is not None and full not in full_vm_names:
                    continue
                sources = self._install_only_sources(vm_info or {})
                if not sources or not self.cluster_can(cluster_name,
                                                       'install-media'):
                    continue
                session = self.session_for_cluster(cluster_name)
                label = f"{cluster_name}/{vm_name}"
                try:
                    outcome = session.eject_install_media(
                        full, sources, dry_run=dry_run,
                        declared_done=declared_done)
                except BoxmanError as exc:
                    self.logger.error(
                        f"vm {label}: could not look for its install-only "
                        f"media: {exc}")
                    problems.append(
                        f"vm {label}: install-only media not checked: {exc}")
                    continue
                if outcomes is not None:
                    outcomes[full] = outcome
                if not outcome.held:
                    if declared_done:
                        # what finish-install did, or its dry run would do:
                        # printed by default
                        self.logger.status(
                            f"vm {label}: no install-only medium is left in "
                            f"its drives; nothing to eject")
                    # ejected by an earlier run, or by hand
                    problems.extend(self._forget_answer_iso(
                        cluster, vm_info, full, dry_run))
                    continue
                held = ', '.join(f"{target} ({source})"
                                 for target, source in outcome.held)
                if outcome.waiting:
                    finish = self.FINISH_INSTALL.format(
                        vm=f"{cluster_name}_{vm_name}")
                    self.logger.info(
                        f"vm {label}: keeping its install-only media "
                        f"{held}: the install is not known to be done, as "
                        f"{outcome.waiting}. They go on the first up or "
                        f"update that finds the installed system's guest "
                        f"agent reporting its root on the boot disk; once "
                        f"the install is done, a guest without an agent can "
                        f"be told so: {finish}")
                    continue
                why = ("its install is declared done" if declared_done
                       else "its install is done")
                if outcome.would_eject:
                    self.logger.status(
                        f"[dry-run] vm {label}: would eject its install-only "
                        f"media {held}, now that {why}")
                    continue
                # what finish-install was asked to do is printed by default;
                # for up, update and provision it is one step of theirs
                ejected = self.logger.status if declared_done else self.logger.info
                for target, source in outcome.ejected:
                    ejected(
                        f"vm {label}: ejected install-only medium {source} "
                        f"from {target}: {why}")
                for target, source, reason in outcome.failed:
                    self.logger.error(
                        f"vm {label}: could not eject install-only medium "
                        f"{source} from {target}: {reason}")
                    problems.append(
                        f"vm {label}: install-only medium {source} is still "
                        f"in {target}: {reason}")
                if not outcome.failed:
                    problems.extend(self._forget_answer_iso(
                        cluster, vm_info, full, dry_run))
        return problems

    def finish_install(self, cli_args) -> None:
        """
        ``boxman control finish-install``: declare the selected VMs'
        installs done, and eject their install-only media now.

        For a guest whose installed system runs no guest agent, which
        ``up`` and ``update`` would otherwise wait on for ever, and for
        anyone who knows better than the agent. The media leave whatever
        the agent says and whatever the domain's state: live and from the
        persistent definition of a running guest, from the persistent
        definition alone of one that is shut off. A VM with nothing left to
        eject is a no-op, and says so; once it has run, the next ``up`` and
        ``update`` find no install-only medium attached, so they log nothing
        about it and no longer treat the VM as installing (``update
        --restart`` restarts it).

        A VM named with ``--vms`` that has no install-only media, or that no
        VM is called, is refused, with nothing done: declaring the install
        of such a VM done means nothing. Without ``--vms`` (all), the VMs
        that have none are left out.

        Raises:
            ConfigError: a named VM is unknown or has no install-only media,
                or no selected VM has any.
            ProvisionError: a medium could not be ejected.
        """
        self._update_sessions_with_runtime()
        dry_run = getattr(cli_args, 'dry_run', False)
        chosen = self.finish_install_targets(cli_args)

        # logged where they happen; raised here, together
        failed = self.eject_install_media(chosen, dry_run=dry_run,
                                          declared_done=True)
        self._raise_for_control_failures(failed, 'finish-install')

    def finish_install_targets(self, cli_args) -> list[str]:
        """
        The VMs ``control finish-install`` declares done: the selected ones
        with install-only media. The CLI asks before it starts the runtime
        (``Verb.precheck``): the config and the arguments alone decide.

        Raises:
            ConfigError: a named VM is unknown or has no install-only media,
                or no selected VM has any (see :meth:`finish_install`).
        """
        # its VMs are selected by their clusters' workdirs
        self.validate_cluster_workdirs()
        # a name no VM has is refused below, with the others
        targets = self._select_vm_targets(cli_args, refuse_unknown=False)

        vms_raw = getattr(cli_args, 'vms', None) or 'all'
        named = (set() if str(vms_raw).strip().lower() == 'all' else
                 {v.strip() for v in str(vms_raw).split(',') if v.strip()})
        # a VM of a cluster left out of this command is there, and skipped
        # with the rest of its cluster
        found = {name for _full, cluster_name, vm_name, _wd
                 in self._select_vm_targets(cli_args, with_left_out=True,
                                            refuse_unknown=False)
                 for name in (vm_name, f"{cluster_name}_{vm_name}")}
        problems = [f"there is no VM '{name}'"
                    for name in sorted(named - found)]

        chosen = []
        for full, cluster_name, vm_name, _workdir in targets:
            vm_info = self.config['clusters'][cluster_name]['vms'][vm_name] or {}
            if self._install_only_sources(vm_info):
                chosen.append(full)
            elif named:
                problems.append(
                    f"vm {cluster_name}/{vm_name} has no install-only media "
                    f"(no cdroms: entry with install_only: true), so it has "
                    f"no install to declare done")
        if not problems and not chosen:
            problems.append("no selected VM has install-only media")
        if problems:
            raise ConfigError(
                "control finish-install: " + "; ".join(problems)
                + " -- nothing was ejected")
        return chosen

    def _forget_answer_iso(self, cluster: dict[str, Any],
                           vm_info: dict[str, Any], full_vm_name: str,
                           dry_run: bool) -> list[str]:
        """
        Remove the answer ISO of a VM no drive holds it in any more: the
        install has no use for it, and it holds the Administrator password.
        Returns the problem, if it could not be.
        """
        if dry_run or self.unattend_of(vm_info) is None:
            return []
        try:
            self.remove_answer_media(full_vm_name, [cluster['workdir']])
        except BoxmanError as exc:
            self.logger.error(str(exc))
            return [str(exc)]
        return []

    def _destroy_vm_and_disks(
        self, cluster_name: str, cluster: dict[str, Any], vm_name: str, vm_info: dict[str, Any]
    ) -> None:
        """
        Fully destroy a single VM: stop/undefine it and remove the storage
        it owns (see :meth:`_teardown_vm`).

        Designed to be called in a separate process per VM during deprovision.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
        workdir = cluster['workdir']

        self.logger.info(f"destroying vm {full_vm_name}")
        # The config is known here, so a domain without any ownership record
        # (one that predates it) still has its declared disks removed by
        # name, as before the records existed.
        legacy_disks = [
            disk_path_for(workdir, disk_logical_name(disk),
                          driver_type=(disk.get('driver') or {}).get(
                              'type', 'qcow2'),
                          disk_prefix=full_vm_name)
            for disk in (vm_info.get('disks') or [])
            if isinstance(disk, dict)
        ]
        self._teardown_vm(self.session_for_cluster(cluster_name),
                          full_vm_name, disk_dirs=[workdir],
                          legacy_disks=legacy_disks)
        # The domain is confirmed gone: _teardown_vm raises otherwise. Looked
        # for whatever the config says now: one edited since -- os:,
        # unattend:, boot_order -- still leaves the ISO the VM was made with.
        # A lookup that fails is fatal only for a VM that has one by its
        # config; for the others it is another directory's business.
        self.remove_answer_media(full_vm_name, [workdir],
                                 strict=self.unattend_of(vm_info) is not None)

    def _destroy_removed_vm(self, full_vm_name: str) -> None:
        """
        Destroy a VM that has been removed from the config, and the storage
        it owns (see :meth:`_teardown_vm`).

        Its disk directories come from libvirt, since the config no longer
        says where it lived, and a domain without ownership records keeps its
        extra disks: with the config gone there is nothing to name them by.
        """
        self.logger.info(f"removing VM {full_vm_name} (no longer in config)")
        # The VM is gone from the config, so its cluster cannot be read
        # from it; session_for_vm gives it the session of the VM clusters,
        # whose provider's listing found it -- not the default session,
        # which may be docker-compose's.
        self._teardown_vm(self.session_for_vm(full_vm_name), full_vm_name,
                          disk_dirs=None, legacy_disks=None)
        # its cluster may be gone from the config too, and the full name is
        # unique to it, so every workdir is looked in
        self.remove_answer_media(full_vm_name, self._cluster_workdirs(),
                                 strict=False)

    def _retire_stale_teardown_locators(self) -> None:
        """
        Remove the teardown locators of this project's VMs whose inventory
        no longer exists: ``destroy`` has just removed the workspace a VM
        teardown that kept a file saved it in. Such a locator protects
        nothing any more, yet would fail every later teardown of the same
        VMs closed. One whose inventory is still there — saved beside a boot
        disk outside the workspace — still protects what that teardown kept,
        and stays; so does one that cannot be read, or whose inventory cannot
        be confirmed gone (:func:`entry_exists`), named in a warning. Nothing
        here fails ``destroy``.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name in cluster.get('vms') or {}:
                full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
                locator = teardown_locator_path(teardown_locator_dir(),
                                                full_vm_name)
                try:
                    inventory = read_teardown_locator(locator, full_vm_name)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, RecursionError) as exc:
                    self.logger.warning(
                        f"{full_vm_name}: left the teardown locator {locator} "
                        f"in place: it could not be read ({exc})")
                    continue
                try:
                    gone = not entry_exists(inventory)
                except OSError as exc:
                    self.logger.warning(
                        f"{full_vm_name}: left the teardown locator {locator} "
                        f"in place: whether the inventory it names, "
                        f"{inventory}, is gone could not be told ({exc})")
                    continue
                if not gone:
                    continue
                try:
                    os.remove(locator)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    self.logger.warning(
                        f"{full_vm_name}: could not remove the teardown "
                        f"locator {locator} ({exc})")
                    continue
                self.logger.info(
                    f"{full_vm_name}: removed the teardown locator of "
                    f"{inventory}, which went with the workspace")

    def _vm_disk_records(self, session,
                         full_vm_name: str) -> list[DiskRecord] | None:
        """
        Return boxman's disk ownership records for *full_vm_name* (see
        ``disk_ownership``), or ``None`` when the domain carries none. Must
        run before the domain is undefined.

        Args:
            session: The session the VM lives on, the teardown's own.
            full_vm_name: Full name of the VM.

        Raises:
            ProvisionError: If the records are present but cannot be read.
                That is never grounds for removing a disk, and must not be
                mistaken for "no records", which lets a deprovision fall
                back to removing declared disks by name.
        """
        virsh = VirshCommand(
            provider_config=session.provider_config)
        return read_disk_records(virsh, full_vm_name)

    def _cluster_workdirs(self) -> list[str]:
        """The workdirs of every cluster in the project config."""
        return [
            cluster['workdir']
            for cluster in (self.config.get('clusters') or {}).values()
            if isinstance(cluster, dict) and cluster.get('workdir')
        ]

    def configure_and_start_vms(self) -> None:
        """
        Configure (cpu/mem, network interfaces, disks) and start all VMs in parallel.

        Each VM is handled in its own process so all VMs are configured and
        started concurrently.
        """
        processes = [
            (f"{cluster_name}/{vm_name}", self._configure_and_start_vm,
             (cluster_name, cluster, vm_name, vm_info))
            for cluster_name, cluster in self._vm_clusters.items()
            for vm_name, vm_info in cluster['vms'].items()
        ]
        _results, failures = self._run_parallel(
            processes, op_label='configure and start vm')
        if failures:
            names = ', '.join(sorted(failures))
            raise ProvisionError(
                f"configure/start failed for {len(failures)} VM(s) ({names}); "
                f"see the preceding per-VM errors for the cause.")

    def _get_project_vm_names(self) -> list[str]:
        """
        Return the list of fully-qualified VM names that would be
        created by provisioning the current config.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        vm_names = []
        for cluster_name, cluster in self.config.get('clusters', {}).items():
            for vm_name in cluster.get('vms', {}).keys():
                vm_names.append(f"{prj_name}_{cluster_name}_{vm_name}")
        return vm_names

    def _unit_sessions(self) -> list[tuple[Any, list[str]]]:
        """
        Each session that reads which of its clusters' VMs exist (its
        provider has ``units``), once, with the full names of the VMs of
        its clusters, in config order. Clusters of one provider share a
        session, so a project of several asks it once.

        The clusters are those :attr:`_vm_clusters` hands on, so a cluster
        this command leaves out is not asked. One whose provider cannot
        read its VMs yet (VirtualBox, which has no capability) is not asked
        either: its VMs read as not there, as they always have.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        groups: list[tuple[Any, list[str]]] = []
        for cluster_name, cluster in self._vm_clusters.items():
            if not self.cluster_can(cluster_name, 'units'):
                continue
            session = self.session_for_cluster(cluster_name)
            names = [f"{prj_name}_{cluster_name}_{vm_name}"
                     for vm_name in (cluster.get('vms') or {})]
            for known, known_names in groups:
                if known is session:
                    known_names.extend(names)
                    break
            else:
                groups.append((session, names))
        return groups

    def _sessions_for_every_unit(self) -> list[Any]:
        """
        The sessions to ask for every VM of this project, those the config
        no longer names among them: each one :meth:`_unit_sessions` gives.
        A VM the config lacks is in no cluster; with no VM cluster left, it
        is the default session's, as for :meth:`_shared_session`, when the
        project's provider has ``units``.
        """
        sessions = [session for session, _names in self._unit_sessions()]
        if sessions or self.provider is None:
            return sessions
        spec = provider_spec(primary_provider_type(self.config))
        return ([self.provider]
                if spec is not None and 'units' in spec.capabilities else [])

    def _find_existing_project_vms(self) -> list[str]:
        """
        The full names of the project's VMs that already exist (in any
        state), as each cluster's session lists them.
        """
        groups = self._unit_sessions()
        expected = [name for _session, names in groups for name in names]
        if not expected:
            return []

        existing: set[str] = set()
        for session, _names in groups:
            try:
                existing.update(session.unit_names())
            except ProvisionError:
                self.logger.warning("could not query existing VMs via virsh")
                return []
        return [vm for vm in expected if vm in existing]

    def _find_all_existing_project_vms(self) -> list[str]:
        """
        Every VM that exists and belongs to this project (carries its
        prefix), whether or not the current config still names it.
        """
        project = self.config.get("project", "")
        prj_prefix = f"bprj__{project}__bprj_"

        found: list[str] = []
        for session in self._sessions_for_every_unit():
            try:
                names = session.unit_names()
            except ProvisionError:
                self.logger.warning("could not query existing VMs via virsh")
                return []
            found.extend(name for name in names
                         if name.startswith(prj_prefix) and name not in found)
        return found

    def _confirm_project_torn_down(self) -> tuple[bool, str]:
        """
        Positively confirm that no VM of this project is left.

        Fails closed. The evidence has to be a **successful** listing, from
        each session that can give one (:meth:`_sessions_for_every_unit`),
        with no VM carrying this project's prefix. A docker-compose-only
        project has no VMs to look for and must not acquire a libvirt
        dependency, so it confirms immediately. A listing that could not be
        had is reported as "not confirmed", never as "nothing left" — the
        callers use this to decide whether it is safe to delete the
        workspace and forget the project, and both are unrecoverable if
        resources actually survived.

        Returns:
            ``(True, '')`` when the teardown is confirmed complete, otherwise
            ``(False, reason)``.
        """
        prj_prefix = f"bprj__{self.config.get('project', '')}__bprj_"
        survivors: set[str] = set()
        for session in self._sessions_for_every_unit():
            try:
                names = session.unit_names()
            except ProvisionError:
                return False, ("could not query libvirt to confirm the "
                               "teardown completed")
            survivors.update(name for name in names
                             if name.startswith(prj_prefix))
        if survivors:
            return False, f"VMs are still defined: {', '.join(sorted(survivors))}"
        return True, ''

    #: How libvirt spells a domain that is defined but not running. Both
    #: spellings appear across virsh versions and output modes.
    _SHUT_OFF_STATES = frozenset({'shut off', 'shutoff'})

    #: The states in which a domain is known not to be running: as virsh
    #: prints them, plus boxman's own 'managedsave' (see _get_vm_states) and
    #: 'not defined' for a VM libvirt does not list. Where it decides
    #: whether a VM is expected to answer, any other state -- 'running', or
    #: one this set does not know, as virsh translates them under a
    #: non-English locale -- counts as running, so an unreadable state
    #: fails closed (#223).
    _NOT_RUNNING_STATES = frozenset({
        'shut off', 'shutoff', 'paused', 'managedsave', 'saved', 'crashed',
        'in shutdown', 'pmsuspended', 'dying', 'not defined',
    })

    def _get_vm_states(self) -> dict[str, str]:
        """
        A mapping of project VM name -> state string for the project VMs
        that exist, as each cluster's session reads them
        (:meth:`_unit_sessions`).

        State strings are as returned by ``virsh list --all`` — 'running',
        'shut off', 'paused', … — with one addition: a domain libvirt
        reports as 'shut off' that also holds managed saved state is
        reported as ``'managedsave'`` (the session's ``unit_states``, with
        ``managed_save``). Without it, ``up`` would boot a saved guest from
        scratch, discarding the memory image ``down`` had just written
        (#164 FB-3).

        Returns:
            Dict mapping full VM name to its state, only for VMs that exist.

        Raises:
            ProvisionError: if a session cannot be asked. Returning an empty
                mapping used to read as "no VM exists", which sends ``up``
                down the full-provision path against a project whose domains
                are merely unreachable (#164 FB-3).
        """
        states: dict[str, str] = {}
        for session, names in self._unit_sessions():
            if not names:
                continue
            for vm_name, (_id, vm_state) in session.unit_states(
                    names, managed_save=True).items():
                states[vm_name] = vm_state
        return states

    def _vm_states_if_known(self) -> dict[str, str] | None:
        """
        :meth:`_get_vm_states`, or None when the states cannot be had.

        For the steps that only need to know which VMs are running -- the
        ssh setup, the wait for addresses -- and must not turn a failed
        query into a failed command: None, logged, leaves them treating
        every VM as running, which is how they behaved before they asked.
        A project with no cluster whose VMs' states can be read has no
        states to ask for, and gets None too rather than an empty mapping,
        which would read as "no VM exists".
        """
        if not any(self.cluster_can(name, 'units') for name in self._vm_clusters):
            return None
        try:
            return self._get_vm_states()
        except ProvisionError as exc:
            self.logger.warning(
                f"could not read the VMs' states, so every VM is treated as "
                f"running: {exc}")
            return None

    ### end netlab CLI handlers ####
    ### update (runtime modification) functions ####
    def _clone_and_configure_new_vms(self, new_vm_names: set) -> None:
        """
        Clone and configure only the VMs whose full names are in new_vm_names.

        Reuses the same logic as provision (clone + configure + start) but
        filters to just the specified VMs.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'

        # pre-define storage pools for workdirs of new VMs
        seen_workdirs: set = set()
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name in cluster['vms']:
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full in new_vm_names:
                    workdir = os.path.abspath(os.path.expanduser(cluster['workdir']))
                    if workdir not in seen_workdirs:
                        seen_workdirs.add(workdir)
                        self._ensure_libvirt_storage_pool(workdir, cluster_name)

        # clone new VMs (parallel with retry)
        # resolve isos/cdroms/networks in place so both the clone subprocesses
        # and the configure/start step below see the resolved values.
        # Scoped to the new VMs: fetching media for guests that already exist
        # can overwrite an ISO one of them currently has open (#164 FB-5).
        self._resolve_iso_config(new_vm_names)
        cloned = False
        try:
            # an unattended Windows install among them (checked by _update
            # before anything was reconciled)
            self.build_answer_media(new_vm_names)
            self._clone_new_vms(new_vm_names)
            cloned = True
        finally:
            if not cloned:
                self.discard_unused_answer_media(new_vm_names)
        self._configure_new_vms(new_vm_names)

    def _clone_new_vms(self, new_vm_names: set) -> None:
        """:meth:`_clone_and_configure_new_vms`'s clone step."""
        prj_name = f'bprj__{self.config["project"]}__bprj'
        clone_tasks = []
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in cluster['vms'].items():
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full in new_vm_names:
                    vm_info = {
                        **vm_info,
                        CLONE_GUEST_HOSTNAME_KEY: self.guest_hostname(
                            vm_name, vm_info),
                    }
                    # its own cluster's session, as in :meth:`_clone_all`
                    clone_tasks.append(
                        (self.session_for_cluster(cluster_name), cluster,
                         vm_info, full))

        # Abort the update if any clone worker fails — same guard as
        # :meth:`clone_vms` to prevent downstream configure/start steps
        # from running against VMs that were never defined. _run_parallel
        # reports raised/killed workers as failures, not just non-zero
        # exitcodes.
        _results, failures = self._run_parallel(
            [(new_vm_name, _clone_with_retry,
              (session, cluster, vm_info, new_vm_name))
             for session, cluster, vm_info, new_vm_name in clone_tasks],
            op_label='clone vm',
            on_result=self._collect_clone_result)
        if failures:
            names = ', '.join(sorted(failures))
            raise ProvisionError(
                f"clone failed for {len(failures)} new VM(s) ({names}); "
                f"aborting update. See the preceding clone or "
                f"guest-sanitizer log for the underlying cause and "
                f"remediation.")

    def _configure_new_vms(self, new_vm_names: set) -> None:
        """:meth:`_clone_and_configure_new_vms`'s configure/start step."""
        prj_name = f'bprj__{self.config["project"]}__bprj'
        # configure and start new VMs (parallel)
        configure_tasks = []
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in cluster['vms'].items():
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full in new_vm_names:
                    configure_tasks.append((cluster_name, cluster, vm_name, vm_info))

        _results, failures = self._run_parallel(
            [(f"{cluster_name}/{vm_name}", self._configure_and_start_vm,
              (cluster_name, cluster, vm_name, vm_info))
             for cluster_name, cluster, vm_name, vm_info in configure_tasks],
            op_label='configure and start vm')
        if failures:
            names = ', '.join(sorted(failures))
            raise ProvisionError(
                f"configure/start failed for {len(failures)} new VM(s) "
                f"({names}); aborting update.")

    def _update_single_vm(
        self,
        cluster_name: str,
        cluster: dict[str, Any],
        vm_name: str,
        vm_info: dict[str, Any],
        result_queue: Queue,
        dry_run: bool = False,
        allow_restart: bool = False,
        force_restart: bool = False,
        install_done: bool = False,
    ) -> None:
        """
        Diff and apply updates to a single existing VM through its own
        cluster's session (``update_vm``). Runs in its own process.

        Results are put into result_queue as:
            (vm_name, {'status': 'no_change'|'updated'|'needs_restart'|'failed', 'details': str})
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'
        full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
        workdir = os.path.abspath(os.path.expanduser(cluster.get('workdir', '.')))

        try:
            # every read and change below is the VM's own cluster's session
            session = self.session_for_cluster(cluster_name)
        except Exception as exc:
            self.logger.error(f"VM {vm_name}: update failed: {exc}")
            result_queue.put((vm_name, {
                'status': 'failed',
                'details': str(exc)
            }))
            return
        session.update_vm(
            vm_name, full_vm_name, vm_info, workdir,
            self.FINISH_INSTALL.format(vm=f'{cluster_name}_{vm_name}'),
            result_queue, dry_run=dry_run, allow_restart=allow_restart,
            force_restart=force_restart, install_done=install_done)

    def update_checks(self, cli_args=None) -> None:
        """
        What ``update`` refuses from the config alone, before anything is
        reconciled: it can create direct-boot VMs, and its network
        reconciliation runs before the old validation point, so a bad mac
        was reported only after the networks had changed (#171 A3). The
        CLI makes them before it starts the runtime (``Verb.precheck``);
        ``update`` makes them when the CLI has not, once on a manager
        (:meth:`_first_checks`). The answer media of the VMs it adds are
        not among them: which VMs those are, the host says.
        """
        if not self._first_checks('update'):
            return
        self.validate_cluster_workdirs()
        # update writes no files:, but it makes the VMs a refused key's
        # provision and up would not have
        self.validate_files_keys()
        self.validate_direct_boot_config()
        # a VM with no base_image, an ISO boot with no cdrom to boot: met
        # only for a VM to add, once the networks were reconciled, and
        # never by a dry run
        try:
            self.validate_base_images()
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        self.validate_clone_identity_config()
        self.validate_network_config()
        # an ISO the runtime cannot see: met as a VM was cloned, once the
        # networks were reconciled, or as a VM already there failing
        self.validate_iso_runtime()
        # a cdrom naming no isos: entry: the same, for every VM, and never
        # by a dry run of a VM to add
        self.validate_cdroms()
        self.validate_snapshot_dirs()
        self.validate_guest_os_config()

    def update(self, cli_args):
        """Apply config changes, then report every clone that degraded.

        See :meth:`_update`. The report is in a ``finally`` for the same
        reason as in ``provision``: a failure later in the run -- or in the
        same clone batch -- must not swallow a degradation already collected.
        """
        try:
            self._update(cli_args)
        finally:
            self.report_clone_degradations()

    def _update(self, cli_args):
        """
        Apply config changes to already-provisioned VMs.

        Compares the desired state in conf.yml against actual VM state in
        libvirt and applies only the changes needed:
          - New VMs in config are cloned, configured, and started
          - CPU/memory changes are applied (hot if possible, cold otherwise)
          - New disks are created and attached
          - Existing disks are resized (grow only)
          - Removed VMs (in libvirt but no longer in config) are destroyed

        Use --dry-run to preview changes without applying them.
        Use --yes to skip the confirmation prompt for VM removal.
        """
        config = self.config

        self.update_checks(cli_args)
        # A new VM installed unattended needs its password, its computer
        # name and its answer file now. Checked where it is built, that came
        # after the network reconcile, the template builds and the download
        # of its ISO.
        if any(True for _ in self._answer_targets()):
            self.validate_answer_media(
                set(self._get_project_vm_names())
                - set(self._find_all_existing_project_vms()))
        dry_run = getattr(cli_args, 'dry_run', False)
        # a dry run's plan is what it was asked to show: printed by default
        plan = self.logger.status if dry_run else self.logger.info
        auto_accept = getattr(cli_args, 'yes', False)
        # Deliberately not `auto_accept or ...`: --yes answers the VM-removal
        # prompt, and someone passing it to avoid an interactive update has
        # not thereby agreed to have a running guest power-cycled (#164 C1).
        # --force-restart implies --restart, and also restarts a VM whose
        # install is not known to be done, which --restart skips (G7).
        force_restart = getattr(cli_args, 'force_restart', False)
        allow_restart = getattr(cli_args, 'restart', False) or force_restart

        # Collected across the phases below and raised once at the very end:
        # a VM that fails to update must not leave the command reporting
        # success, but it must also not stop the remaining independent work
        # (other VMs, removals, ssh config) from completing.
        update_failures: list[str] = []

        # ensure provider configs reflect runtime settings. Every VM below is
        # cloned, diffed, changed and removed with its own cluster's session.
        self._update_sessions_with_runtime()

        # --- networks first ---
        # a new VM further down may be wired to a network that does not exist
        # yet, and this runs before the early return below so that a change
        # which only touches networks is not silently a no-op
        if dry_run:
            self.plan_shared_bridges()
        else:
            self.ensure_shared_bridges()
        network_results = self.reconcile_networks(
            dry_run=dry_run,
            allow_recreate=getattr(cli_args, 'recreate_networks', False),
            auto_accept=auto_accept)

        self.report_network_results(network_results)

        self.raise_on_network_failures(network_results)

        # --- categorize VMs ---
        expected_vms = set(self._get_project_vm_names())
        all_existing_vms = set(self._find_all_existing_project_vms())
        # a cluster this command leaves out (its provider cannot update; the
        # CLI said so): its VMs are neither added nor changed. They are still
        # expected, so none of them is taken for a VM removed from the config.
        left_out = self._vm_names_left_out()

        new_vm_names = expected_vms - all_existing_vms - left_out
        update_vm_names = (expected_vms & all_existing_vms) - left_out
        removed_vm_names = all_existing_vms - expected_vms

        if not new_vm_names and not update_vm_names and not removed_vm_names:
            plan("no VMs to add, update, or remove")
            return

        # --- summary ---
        if new_vm_names:
            short = [n.split('_')[-1] for n in sorted(new_vm_names)]
            plan(f"VM(s) to add: {', '.join(short)}")
        if update_vm_names:
            short = [n.split('_')[-1] for n in sorted(update_vm_names)]
            plan(f"VM(s) to update: {', '.join(short)}")
        if removed_vm_names:
            short = [n.split('_')[-1] for n in sorted(removed_vm_names)]
            plan(f"VM(s) to remove: {', '.join(short)}")

        # --- confirmation for destructive removal ---
        if removed_vm_names and not dry_run and not auto_accept:
            short = [n.split('_')[-1] for n in sorted(removed_vm_names)]
            print(
                f"\nThe following VM(s) will be permanently destroyed: "
                f"{', '.join(short)}")
            print(
                "This will stop the VM(s), remove their disks, and "
                "clean up all associated resources.\n")
            try:
                answer = input("Proceed? [y/N] ").strip().lower()
            except EOFError:
                # nothing is attached to stdin (a cron run, a pipeline):
                # treat that as a no rather than a traceback — same guard
                # as destroy/destroy_runtime (#85 item 16)
                print("No input available, aborted.")
                return
            if answer not in ("y", "yes"):
                print("Aborted.")
                return

        # --- handle new VMs ---
        if new_vm_names:
            if dry_run:
                self.logger.status("[dry-run] would clone and configure new VMs")
            else:
                # expand any `base_image: oci://…` into implicit templates
                # before resolving/cloning (the clone path needs a VM name).
                self._expand_oci_base_images()
                # ensure templates exist -- cloning from one that failed to
                # build produces VMs whose cloud-init never ran
                if not self.ensure_templates_exist():
                    raise ProvisionError(
                        "aborting: not every template could be created")

                self._clone_and_configure_new_vms(new_vm_names)

                # wait for IPs on new VMs
                self.logger.info("waiting for new VMs to get IP addresses...")
                self.wait_for_vm_ips(new_vm_names, max_wait=300)

                # eject cdrom on new VMs
                for vm_name in new_vm_names:
                    self.session_for_vm(vm_name).eject_cdrom(vm_name)

        # --- handle existing VMs ---
        if update_vm_names:
            prj_name = f'bprj__{config["project"]}__bprj'
            result_queue: Queue = Queue()

            # An ISO-boot VM's install-only media go once its install is
            # done (G7). They are not part of the diff below, which never
            # compares them; a dry run says what it would eject.
            eject_outcomes: dict = {}
            update_failures.extend(self.eject_install_media(
                update_vm_names, dry_run=dry_run, outcomes=eject_outcomes))
            # a dry run did not eject what the real run would, before its
            # diff; for those VMs the install is done all the same
            done_installs = {name for name, outcome in eject_outcomes.items()
                             if outcome.would_eject}

            # Resolve declared media to real local paths *before* diffing.
            # The differ cannot tell an unresolved entry from a resolved one,
            # and an unresolved cdrom read as "remove the ISO that is
            # attached": os.path.abspath('') is the working directory, which
            # matches nothing, so the guest's install ISO landed in
            # removed_cdroms (#164 FB-5).
            #
            # Resolution here downloads nothing, so --dry-run stays free of
            # side effects and an update that changes only a CPU count does
            # not reach for the network.
            # A dry run resolves paths but never downloads, so previewing
            # an update stays free of side effects.
            media_failures = self._normalize_cdroms_for_update(
                update_vm_names, allow_fetch=not dry_run)

            update_tasks = []
            skipped_media = {}
            for cluster_name, cluster_cfg in self._vm_clusters.items():
                for vm_name, vm_info in cluster_cfg['vms'].items():
                    full = f"{prj_name}_{cluster_name}_{vm_name}"
                    if full not in update_vm_names:
                        continue
                    if full in media_failures:
                        # This VM's media could not be had (a download, a
                        # checksum; a name isos: lacks is refused first, by
                        # update_checks). Fail it on its own rather than
                        # aborting the run — one ISO should not stop every
                        # other VM from reconciling.
                        skipped_media[vm_name] = media_failures[full]
                        continue
                    update_tasks.append(
                        (cluster_name, cluster_cfg, vm_name, vm_info))

            # _run_parallel reports raised/killed workers as failures;
            # merge those into the collected results below so a dying
            # worker lands in the failed summary instead of vanishing.
            _res, parallel_failures = self._run_parallel(
                [(f"{cluster_name}/{vm_name}", self._update_single_vm,
                  (cluster_name, cluster_cfg, vm_name, vm_info,
                   result_queue, dry_run, allow_restart, force_restart,
                   f"{prj_name}_{cluster_name}_{vm_name}" in done_installs))
                 for cluster_name, cluster_cfg, vm_name, vm_info in update_tasks],
                op_label='update vm')

            # collect and print results
            results = {}
            while not result_queue.empty():
                vm_name, result = result_queue.get()
                results[vm_name] = result
            for label, reason in parallel_failures.items():
                results.setdefault(label.split('/')[-1], {
                    'status': 'failed',
                    'details': reason,
                })
            # VMs whose declared media could not be resolved never ran.
            for vm_name, reason in skipped_media.items():
                results[vm_name] = {
                    'status': 'failed',
                    'details': f"could not resolve declared media: {reason}",
                }

            # print summary
            no_change = [n for n, r in results.items() if r['status'] == 'no_change']
            updated = [n for n, r in results.items() if r['status'] == 'updated']
            needs_restart = [
                n for n, r in results.items()
                if r['status'] == 'needs_restart']
            failed = [n for n, r in results.items() if r['status'] == 'failed']
            dry_run_items = [n for n, r in results.items() if r['status'] == 'dry_run']

            if dry_run_items:
                self.logger.status("--- dry-run summary ---")
                for vm_name in dry_run_items:
                    self.logger.status(f"  {vm_name}: {results[vm_name]['details']}")

            # what the update found or did, dry run or not: printed by
            # default; what it changed on each VM is the detail
            if no_change:
                self.logger.status(f"no changes: {', '.join(no_change)}")
            if updated:
                self.logger.status(f"updated: {', '.join(updated)}")
                for vm_name in updated:
                    self.logger.info(f"  {vm_name}: {results[vm_name]['details']}")
            if needs_restart:
                self.logger.warning(
                    f"restart required: {', '.join(needs_restart)}")
                for vm_name in needs_restart:
                    self.logger.warning(
                        f"  {vm_name}: {results[vm_name]['details']}")
            if failed:
                self.logger.error(f"failed: {', '.join(failed)}")
                for vm_name in failed:
                    self.logger.error(f"  {vm_name}: {results[vm_name]['details']}")
                update_failures.extend(
                    f"{vm_name}: {results[vm_name]['details']}"
                    for vm_name in failed)

        # --- handle removed VMs ---
        if removed_vm_names:
            if dry_run:
                self.logger.status("[dry-run] would destroy the following VMs:")
                for vm_name in sorted(removed_vm_names):
                    self.logger.status(f"  {vm_name}")
            else:
                processes = [
                    (vm_name, self._destroy_removed_vm, (vm_name,))
                    for vm_name in removed_vm_names
                ]
                _res, destroy_failures = self._run_parallel(
                    processes, op_label='destroy removed vm')
                update_failures.extend(
                    f"{label}: {reason}"
                    for label, reason in sorted(destroy_failures.items()))

                # the ones that failed are named in the error the run ends
                # with, not counted here
                removed = sorted(set(removed_vm_names) - set(destroy_failures))
                if removed:
                    short = [n.split('_')[-1] for n in removed]
                    self.logger.status(
                        f"removed {len(removed)} VM(s): {', '.join(short)}")

        # regenerate SSH config and display connect info
        if not dry_run:
            # a recreated network power-cycles the guests attached to it, so
            # the addresses the ssh config is written from do not exist yet
            if any(outcome in ('recreated', 'partial')
                   for outcome in network_results.values()):
                self.wait_for_vm_ips(self._vms_worth_waiting_for())
            # A running VM that did not get its key fails the update, like
            # any VM that did not update; one that is not running is
            # expected and only warned about. The VMs cloned above are
            # `fresh`: whatever the ssh config says about their aliases
            # belongs to a domain that no longer exists.
            try:
                self.setup_ssh_access(fresh=new_vm_names,
                                      hold_untrusted_pairs=True)
            except SSHAccessError as exc:
                update_failures.extend(exc.failures)
            self.connect_info()

        if update_failures:
            raise ProvisionError(
                f"update finished with {len(update_failures)} failure(s): "
                + "; ".join(update_failures))

    ### end update functions ####
