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
from boxman.loggers.logger import suppressed
from boxman.manager_parts.images import ImagesMixin
from boxman.providers.libvirt.clone_vm import (
    CLONE_DEGRADATIONS_KEY,
    CLONE_GUEST_HOSTNAME_KEY,
    CLONE_WARNINGS_KEY,
    IDENTITY_POLICIES,
    CloneDegradation,
)
from boxman.providers.libvirt.commands import VirshCommand
from boxman.providers.libvirt.disk import disk_path_for
from boxman.providers.libvirt.disk_cleanup import (
    RECORDS_NONE,
    RECORDS_PRESENT,
    RECORDS_UNKNOWN,
    RECORDS_UNREADABLE,
    StorageInventory,
    boot_family_candidates,
    entry_exists,
    file_identities,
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


class _SameFiles:
    """Files, matched by their name as given or by their identity
    (``os.stat``, links followed); a file whose identity cannot be read is
    matched by its name alone."""

    def __init__(self) -> None:
        self._names: set[str] = set()
        self._identities: set[tuple[int, int]] = set()

    @staticmethod
    def _identity(path: str) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def add(self, path: str) -> None:
        self._names.add(path)
        identity = self._identity(path)
        if identity is not None:
            self._identities.add(identity)

    def __contains__(self, path: object) -> bool:
        return (path in self._names
                or self._identity(path) in self._identities)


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
                        self.logger.info(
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
                    self.logger.info(
                        f"[dry-run] vm {label}: would eject its install-only "
                        f"media {held}, now that {why}")
                    continue
                for target, source in outcome.ejected:
                    self.logger.info(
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
        targets = self._select_vm_targets(cli_args)

        vms_raw = getattr(cli_args, 'vms', None) or 'all'
        named = (set() if str(vms_raw).strip().lower() == 'all' else
                 {v.strip() for v in str(vms_raw).split(',') if v.strip()})
        # a VM of a cluster left out of this command is there, and skipped
        # with the rest of its cluster
        found = {name for _full, cluster_name, vm_name, _wd
                 in self._select_vm_targets(cli_args, with_left_out=True)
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

        # logged where they happen; raised here, together
        failed = self.eject_install_media(chosen, dry_run=dry_run,
                                          declared_done=True)
        self._raise_for_control_failures(failed, 'finish-install')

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

    def _teardown_vm(self,
                     session,
                     full_vm_name: str,
                     disk_dirs: list[str] | None,
                     legacy_disks: list[str] | None) -> None:
        """
        Undefine *full_vm_name* and remove the storage it owns — the one
        storage-removal routine of every VM teardown.

        libvirt deletes nothing (see ``DestroyVM.force_undefine_vm``): the
        storage is inventoried while the domain still exists, and only once
        it is positively confirmed gone does
        :func:`~boxman.providers.libvirt.disk_cleanup.remove_vm_storage`
        remove what that inventory says the VM owns. Every file kept is
        named in a warning, and the storage pools that held a removed file
        are refreshed.

        Args:
            session: The libvirt session the VM lives on.
            full_vm_name: Full name of the VM.
            disk_dirs: Where its boot disk family lives; ``None`` to take the
                directories of its attached disks from libvirt.
            legacy_disks: Its config-declared extra disks by name, removed
                only when the domain carries no ownership record at all;
                ``None`` when the config is not known.

        Raises:
            ProvisionError: If the domain's storage cannot be inventoried
                while it still exists, or it cannot be confirmed gone. Its
                storage is left in place either way.
        """
        inventory = self._capture_vm_storage(
            session, full_vm_name, disk_dirs, legacy_disks)

        session.destroy_vm(full_vm_name)
        if not session.confirm_vm_absent(full_vm_name):
            session.destroy_vm(full_vm_name, force=True)

        # Removing storage is gated on a *positive* confirmation that the
        # domain is gone. destroy_vm()'s return value cannot carry that: it
        # reports success when the libvirt query itself could not be
        # answered, so an outage looked like a finished teardown and the
        # qcow2 files were removed out from under a still-running guest.
        if not session.confirm_vm_absent(full_vm_name):
            raise ProvisionError(
                f"{full_vm_name}: could not confirm the domain was "
                f"undefined; leaving its disks in place rather than removing "
                f"storage under a possibly-live guest")

        # what every domain uses, asked once -- by the storage removal, and
        # by the removal of the overlays of its CDROM images its restores
        # left for later -- after the domain is gone: no domain starts using
        # either in between
        scans: list = []

        def paths_in_use():
            if not scans:
                scans.append(session.disk_paths_in_use())
            return scans[0]

        # remove_vm_storage() raises on a filesystem error, which reaches
        # _run_parallel's failure handling. Other domains' overlays are
        # asked about only where one can be removed: in a disk_snapshot_dir
        overlay_dirs = self._cluster_disk_snapshot_dirs()
        try:
            outcome = remove_vm_storage(
                inventory, self._cluster_workdirs(), paths_in_use,
                memory_dirs=self._cluster_memory_snapshot_dirs(),
                recorded_in_use=lambda: session.snapshot_files_in_use(
                    overlays_too=bool(overlay_dirs)),
                overlay_dirs=overlay_dirs)
        finally:
            # the overlays libvirt made of its CDROM images that its
            # restores left beside them for later, however the storage
            # removal ended: its snapshots went with the domain, and no
            # later command asks for them by its name. What it keeps it
            # names, and keeps on record
            self._remove_pending_iso_overlays(session, full_vm_name,
                                              paths_in_use)
        for path, reason in outcome.kept:
            self.logger.warning(
                f"{full_vm_name}: left {path} in place because {reason}")
        self._name_memory_images_left(full_vm_name, inventory, outcome)
        # The saved inventory and its locator stay while the inventory still
        # protects a kept file, so a retry keeps it too; with nothing kept
        # they have done their job. The inventory goes first (a locator left
        # without it fails a retry closed), and before the pools are
        # refreshed, which would otherwise list it (a directory pool lists
        # hidden files too).
        removed = list(outcome.removed)
        if not outcome.kept:
            if inventory.saved_at:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(inventory.saved_at)
                    if removed:
                        removed.append(inventory.saved_at)
            if inventory.locator_at:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(inventory.locator_at)
        if removed:
            session.refresh_pools_holding(removed)

    def _remove_pending_iso_overlays(self, session, full_vm_name: str,
                                     paths_in_use) -> None:
        """
        Remove the overlays of its CDROM images that restores of
        *full_vm_name*, now undefined, left for later
        (``LibVirtSession.remove_pending_iso_overlays``), on the teardown's
        own scan, *paths_in_use*. Housekeeping: a failure is warned about,
        and what is kept stays on record, where ``snapshot prune --dry-run``
        names it.

        Only a session whose provider keeps VM storage gets here, once it
        has said the domain is gone and what every domain uses, so it is
        not asked whether it can.
        """
        try:
            session.remove_pending_iso_overlays(
                full_vm_name, scan=paths_in_use, gone=True)
        except Exception as exc:
            self.logger.warning(
                f"{full_vm_name}: the overlays of its CDROM images left for "
                f"later removal could not be removed "
                f"({type(exc).__name__}: {exc}); they stay on record, and "
                f"`boxman snapshot prune --dry-run` names them")

    def _name_memory_images_left(self, full_vm_name: str,
                                 inventory: StorageInventory,
                                 outcome) -> None:
        """
        Warn of each memory image of *full_vm_name*'s left after its
        teardown that the teardown did not already name as kept: the image
        is the guest's RAM, and unnamed it would outlive the VM unnoticed.
        The domain is gone, so its snapshots can no longer be restored.

        Two kinds, told apart by what the teardown did, not by where the
        file is:

        * one its snapshots recorded — the ``.raw`` libvirt recorded, or the
          ``.raw.zst`` compression left of it — that is still there: outside
          every cluster workdir and memory_snapshot_dir (left there when a
          cluster's memory_snapshot_dir was changed or unset after the
          snapshot was taken), or not named as boxman names it. One that
          cannot be looked up is named as maybe there.
        * one in a memory_snapshot_dir named as its memory image that none
          of its snapshots recorded, which a teardown never removes by its
          name (:func:`remove_vm_storage`).

        A file is matched by its name as given or by its identity, read with
        ``os.stat`` — never by ``os.path.realpath``, which folds ``..`` past
        a link it cannot read and so can name another file. So an image
        kept, recorded or already named under another name of its file is
        one file, named once.
        """
        reported, recorded_files = _SameFiles(), _SameFiles()
        for path, _reason in outcome.kept:
            reported.add(path)
        for snapshot, recorded in sorted(inventory.memory_images.items()):
            boxman_named = (os.path.basename(recorded)
                            == memory_image_name(full_vm_name, snapshot))
            for path in (recorded, f"{recorded}.zst"):
                recorded_files.add(path)
                what = (f"the memory image of its snapshot '{snapshot}', "
                        f"which can no longer be restored")
                if path in reported:
                    continue
                try:
                    if not entry_exists(path):
                        continue
                except OSError as exc:
                    reported.add(path)
                    self.logger.warning(
                        f"{full_vm_name}: could not tell whether {path} is "
                        f"still there ({exc}) — {what}; if it is, remove it "
                        f"by hand")
                    continue
                reported.add(path)
                why = ("it is outside every cluster workdir and "
                       "memory_snapshot_dir, where a teardown removes "
                       "nothing" if boxman_named else
                       "it is not named as boxman names the memory image of "
                       "that snapshot, so no teardown removes it")
                self.logger.warning(
                    f"{full_vm_name}: left {path} in place because {why} — "
                    f"{what}; remove it by hand")

        for memory_dir in self._cluster_memory_snapshot_dirs():
            try:
                found = memory_image_candidates(memory_dir, full_vm_name)
            except OSError as exc:
                self.logger.warning(
                    f"{full_vm_name}: could not list {memory_dir} ({exc}), a "
                    f"memory_snapshot_dir: a memory image of it there that "
                    f"none of its snapshots recorded is not named")
                continue
            for path in found:
                if path in reported or path in recorded_files:
                    continue
                reported.add(path)
                self.logger.warning(
                    f"{full_vm_name}: left {path} in place because none of "
                    f"its snapshots recorded it, though it is named as one "
                    f"of its memory images — another VM's full name can "
                    f"begin with this one's; remove it by hand if it is "
                    f"this VM's")

    def _capture_vm_storage(self,
                            session,
                            full_vm_name: str,
                            disk_dirs: list[str] | None,
                            legacy_disks: list[str] | None,
                            ) -> StorageInventory:
        """
        Inventory *full_vm_name*'s storage before it is undefined: its block
        devices in both definitions, its ownership records, the backing
        chain of each of its disks, its boot-disk family, the memory images
        and (with a disk_snapshot_dir set) the overlays its snapshots
        recorded, and the identity of every one of those files.

        A domain already gone (an interrupted teardown being retried) is
        inventoried by name only, and its ownership state is *unknown*, not
        "none": whatever record it carried went with it, so its disks are
        never taken for a legacy domain's.

        Raises:
            ProvisionError: If the domain exists but its block devices cannot
                be read — tearing it down blind could remove a CD-ROM or a
                disk that is not its own.
        """
        rows = session.vm_storage_devices(full_vm_name)
        exists = True
        if rows is None:
            if not session.confirm_vm_absent(full_vm_name):
                raise ProvisionError(
                    f"{full_vm_name}: could not read its block devices from "
                    f"libvirt; leaving it defined and its storage in place "
                    f"rather than removing storage blind")
            # already undefined (a teardown that was interrupted): decide
            # with what the interrupted attempt saved before it undefined
            # the domain — its chains read again, now — or, if nothing was
            # saved, by name, keeping all but boxman's own artifact types
            # (remove_vm_storage)
            if disk_dirs is None:
                disk_dirs = self._vm_disk_dirs(full_vm_name, [])
            saved = self._load_saved_inventory(full_vm_name, disk_dirs)
            if saved is not None:
                return self._with_current_chains(session, saved)
            rows, exists = [], False

        disk_sources, media_sources = [], []
        targets: dict[str, str] = {}
        for row in rows:
            if row.type not in LOCAL_SOURCE_TYPES or row.source == '-':
                continue
            bucket = disk_sources if row.device == 'disk' else media_sources
            if row.source not in bucket:
                bucket.append(row.source)
            if row.device == 'disk':
                targets.setdefault(row.source, row.target)

        records, records_state = None, RECORDS_UNKNOWN
        if exists:
            try:
                records = self._vm_disk_records(session, full_vm_name)
            except ProvisionError as exc:
                self.logger.warning(
                    f"{full_vm_name}: {exc}; none of its extra disks will be "
                    f"removed")
                records_state = RECORDS_UNREADABLE
            else:
                records_state = (RECORDS_NONE if records is None
                                 else RECORDS_PRESENT)

        # the memory file each snapshot recorded: the only ones a teardown
        # removes from a memory_snapshot_dir (remove_vm_storage), and named
        # when left where it removes nothing
        memory_images: dict[str, str] = {}
        if exists:
            recorded = session.snapshot_memory_images(full_vm_name)
            if recorded is None:
                self.logger.warning(
                    f"{full_vm_name}: could not read its snapshots, so none "
                    f"of its memory images in a memory_snapshot_dir will be "
                    f"removed, and one recorded elsewhere will not be named")
            else:
                memory_images = recorded

        # every disk's chain, the boot disk's included, and every media
        # source's: a qcow2 CD-ROM can be built on a file the vm also
        # attaches as a disk. What may be removed is decided across all of
        # them (remove_vm_storage).
        sources = [*disk_sources, *media_sources]
        chains = session.backing_chains(sources) if sources else {}

        if disk_dirs is None:
            disk_dirs = self._vm_disk_dirs(full_vm_name, disk_sources)

        # decided with at capture and, for a domain undefined with nothing
        # saved, by the name-based fallback: a cluster workdir that cannot
        # be listed stops the teardown — before the undefine, at capture.
        # Any other directory (an adopted disk's, a root-owned 0711
        # /var/lib/libvirt/images) holds nothing that could be removed —
        # every file outside the cluster workdirs is refused — so one that
        # cannot be listed, once proved none of them, holds no candidates.
        found: set[str] = set()
        for workdir in disk_dirs:
            try:
                found.update(boot_family_candidates(workdir, full_vm_name))
            except OSError as exc:
                if self._none_of_the_cluster_workdirs(full_vm_name, workdir,
                                                      exists):
                    self.logger.debug(
                        f"{full_vm_name}: could not list {workdir} ({exc}); "
                        f"it is outside every cluster workdir, where nothing "
                        f"is removed")
                    continue
                raise ProvisionError(
                    f"{full_vm_name}: could not list {workdir} ({exc}), "
                    f"which holds its boot disk, overlays and memory files; "
                    + ("leaving it defined and its storage in place"
                       if exists else "leaving its storage in place")
                    + " — make that directory readable, then retry") from exc
        if self._cluster_disk_snapshot_dirs():
            # a disk in a disk_snapshot_dir is built on a boot disk in a
            # workdir no listing above may have read: the layers under its
            # own disks are its family one by one, under its names — their
            # directories are never swept for them
            found.update(
                layer for source in disk_sources
                if os.path.basename(source).startswith(f"{full_vm_name}.")
                for layer in (chains or {}).get(source, ())
                if os.path.basename(layer).startswith(f"{full_vm_name}."))
        boot_family = sorted(found)

        # the overlays each snapshot recorded: with its disks and the layers
        # below them, the only files a teardown removes from a
        # disk_snapshot_dir, which it never lists — another VM's full name
        # can begin with this one's and a dot (remove_vm_storage)
        overlays: dict[str, list[str]] | None = None
        overlays_unread = False
        if exists and self._cluster_disk_snapshot_dirs():
            overlays = session.snapshot_overlay_files(full_vm_name)
            if overlays is None:
                overlays_unread = True
                self.logger.warning(
                    f"{full_vm_name}: could not read the overlays its "
                    f"snapshots recorded, one of which can be built on any "
                    f"of its files, so nothing in a disk_snapshot_dir will be "
                    f"removed, nor what that is built on")
        # and what those only a snapshot records are built on: kept, one
        # keeps that too (remove_vm_storage). Unread, so are their chains,
        # which keeps everything: any of its files can be under one.
        recorded_only = snapshot_only_overlays(overlays, sources)
        if overlays_unread:
            overlay_chains = None
        else:
            overlay_chains = (session.backing_chains(recorded_only)
                              if recorded_only else {})
        if overlay_chains is not None:
            # gone already: saved as built on nothing, which a retry tells
            # apart from one it knows nothing of
            for overlay in recorded_only:
                overlay_chains.setdefault(overlay, [])

        files = [*disk_sources, *boot_family, *(legacy_disks or ()),
                 *(record.source for record in records or ()),
                 *(layer for chain in (chains or {}).values()
                   for layer in chain),
                 *(path for recorded in memory_images.values()
                   for path in (recorded, f"{recorded}.zst")),
                 *(path for paths in (overlays or {}).values()
                   for path in paths),
                 *(layer for chain in (overlay_chains or {}).values()
                   for layer in chain)]
        inventory = StorageInventory(
            vm_name=full_vm_name,
            disk_sources=disk_sources,
            media_sources=media_sources,
            records=records,
            records_state=records_state,
            chains=chains,
            boot_family=boot_family,
            legacy_disks=legacy_disks,
            identities=file_identities(files),
            targets=targets,
            memory_images=memory_images,
            overlays=overlays,
            overlay_chains=overlay_chains,
        )
        if exists:
            # saved before the undefine, which drops what it was read from;
            # a retry after an interruption decides with it. Beside the boot
            # disk, with a locator that leads a retry to it wherever that is.
            save_dir = next(
                (os.path.dirname(path) for path in disk_sources
                 if os.path.basename(path).startswith(f"{full_vm_name}.")),
                disk_dirs[0] if disk_dirs else None)
            if save_dir is not None:
                self._save_teardown_inventory(inventory, save_dir)
        return inventory

    def _none_of_the_cluster_workdirs(self, full_vm_name: str,
                                      directory: str, exists: bool) -> bool:
        """
        Whether *directory*, which could not be listed, is proved to be none
        of the cluster workdirs.

        Told by identity — device and inode, symlinks followed — which sees
        through an alias or a bind mount where a path comparison cannot, and
        never guessed: ``os.path.realpath`` answers with the unresolved path
        when a lookup fails, and a workdir configured as ``hidden/work ->
        real`` under an unsearchable ``hidden`` read as another directory
        than ``real``, which was then skipped. Only "not there" is an
        answer: a workdir that does not exist cannot be *directory*, and a
        *directory* gone since it failed to list holds nothing.

        Raises:
            ProvisionError: If *directory* or a cluster workdir cannot be
                resolved — never taken for "none of them".
        """
        leaving = ("leaving it defined and its storage in place" if exists
                   else "leaving its storage in place")

        def identity(path: str, question: str) -> tuple[int, int] | None:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: could not resolve {path} ({exc}) to "
                    f"tell {question}; {leaving} — make it accessible, then "
                    f"retry") from exc
            return (st.st_dev, st.st_ino)

        target = identity(
            os.path.expanduser(directory),
            "whether this directory, which could not be listed either, is "
            "a cluster workdir")
        if target is None:
            return True
        for workdir in self._cluster_workdirs():
            if identity(os.path.expanduser(workdir),
                        f"whether this cluster workdir is {directory}, which "
                        f"could not be listed") == target:
                return False
        return True

    def _save_teardown_inventory(self, inventory: StorageInventory,
                                 save_dir: str) -> None:
        """
        Save *inventory* in *save_dir*, beside the vm's boot disk, and its
        locator under boxman's per-user state dir, keyed by the full vm
        name, both before the undefine: through the locator a retry finds
        the inventory even when the boot disk was outside every directory
        the retry itself would search. An inventory that an earlier locator
        named elsewhere described an earlier definition of the vm; it is
        superseded, and removed.

        Raises:
            ProvisionError: If either cannot be written. The domain stays
                defined: a teardown interrupted after the undefine could not
                be retried safely.
        """
        vm = inventory.vm_name
        locator = teardown_locator_path(teardown_locator_dir(), vm)
        superseded = None
        with contextlib.suppress(OSError, ValueError, RecursionError):
            superseded = read_teardown_locator(locator, vm)
        try:
            saved_at = save_teardown_inventory(inventory, save_dir)
            save_teardown_locator(locator, vm, saved_at)
        except OSError as exc:
            raise ProvisionError(
                f"{vm}: could not save its teardown inventory in {save_dir} "
                f"and record where it is at {locator} ({exc}); leaving it "
                f"defined, since a teardown interrupted after the undefine "
                f"could not be retried safely") from exc
        inventory.saved_at, inventory.locator_at = saved_at, locator
        if (superseded is not None and os.path.realpath(superseded)
                != os.path.realpath(saved_at)):
            try:
                os.remove(superseded)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.logger.warning(
                    f"{vm}: could not remove {superseded}, the teardown "
                    f"inventory of an earlier definition of it ({exc})")

    def _load_saved_inventory(self, full_vm_name: str,
                              disk_dirs: list[str]) -> StorageInventory | None:
        """
        The teardown inventory an earlier, interrupted teardown of
        *full_vm_name* saved, or ``None`` if it saved none.

        Found through its locator, which records where it was saved beside
        the boot disk, wherever that was — never passed over for another.
        With no locator at all (boxman's state dir was cleared), one in
        *disk_dirs* is used. Only a file confirmed not there is absent
        (:func:`entry_exists`): one that cannot be looked up is never taken
        for "none saved".

        Raises:
            ProvisionError: If the locator, or the inventory it or
                *disk_dirs* lead to, cannot be looked up or read — a locator
                whose inventory is missing included. The inventory's
                protections cannot be honoured blind, so nothing is removed;
                check what should stay, then remove the files named.
        """
        locator = teardown_locator_path(teardown_locator_dir(), full_vm_name)
        try:
            located = entry_exists(locator)
        except OSError as exc:
            raise ProvisionError(
                f"{full_vm_name}: the teardown locator at {locator} could "
                f"not be looked up ({exc}); leaving its storage in place — "
                f"make it readable again, or check what should stay and "
                f"remove that file") from exc
        if located:
            try:
                path = read_teardown_locator(locator, full_vm_name)
            except (OSError, ValueError, RecursionError) as exc:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"could not be read ({exc}); leaving its storage in "
                    f"place — check what should stay, then remove that "
                    f"file") from exc
            try:
                present = entry_exists(path)
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"names an inventory at {path}, which could not be "
                    f"looked up ({exc}); leaving its storage in place — make "
                    f"it readable again, or check what should stay and "
                    f"remove both files") from exc
            if not present:
                raise ProvisionError(
                    f"{full_vm_name}: the teardown locator at {locator} "
                    f"names an inventory at {path}, which is missing; "
                    f"leaving its storage in place — check what should "
                    f"stay, then remove {locator}")
            inventory = self._read_saved_inventory(full_vm_name, path,
                                                   locator)
            inventory.locator_at = locator
            return inventory
        for directory in disk_dirs:
            path = teardown_inventory_path(directory, full_vm_name)
            try:
                present = entry_exists(path)
            except OSError as exc:
                raise ProvisionError(
                    f"{full_vm_name}: {path}, where an earlier attempt would "
                    f"have saved its teardown inventory, could not be looked "
                    f"up ({exc}); leaving its storage in place — make it "
                    f"readable again and retry") from exc
            if present:
                return self._read_saved_inventory(full_vm_name, path, None)
        return None

    def _read_saved_inventory(self, full_vm_name: str, path: str,
                              locator: str | None) -> StorageInventory:
        """:func:`load_teardown_inventory` of *path*, which *locator* (if
        any) led to; a file that cannot be read raises ProvisionError."""
        try:
            inventory = load_teardown_inventory(path, full_vm_name)
        except (OSError, ValueError, KeyError, TypeError,
                RecursionError) as exc:
            named = f" (named by the locator {locator})" if locator else ""
            remove = f"remove it and {locator}" if locator else (
                "remove that file")
            raise ProvisionError(
                f"{full_vm_name}: the teardown inventory an earlier attempt "
                f"saved at {path}{named} could not be read ({exc}); leaving "
                f"its storage in place — check what should stay, then "
                f"{remove}") from exc
        self.logger.info(
            f"{full_vm_name}: already undefined; deciding its storage with "
            f"the inventory saved at {path}")
        return inventory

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

    def _with_current_chains(self, session,
                             saved: StorageInventory) -> StorageInventory:
        """
        *saved*, with the backing chains of what is left of its sources read
        again, now.

        A saved inventory carries what a retry can no longer read once the
        domain is gone — its devices, its ownership records and their state,
        the targets, the legacy decision, the identity of every file — but
        not what those files depend on: an image the first attempt kept may
        have been rebased since, in place, on the same inode, and a chain it
        was removing head first may have lost its top. So every saved source
        still there has its chain read again. A disk source removed since
        stands for the topmost layer of its saved chain that is still there,
        whose chain is read in its place: what is left of the disk keeps its
        target, its record and its dependencies. A media source gone since
        has no chain — boxman never removes one, and nothing depends on an
        image that is not there. A chain that cannot be read makes them all
        unknown (``None``), which keeps everything. The overlays only its
        snapshots recorded are read again too, and decided with only as
        they were saved (:meth:`_overlay_chains_now`); what of them this
        retry found is saved first.
        """
        sources = [*saved.disk_sources, *saved.media_sources]
        chains = self._chains_left(
            session, session.backing_chains(sources) if sources else {},
            saved.disk_sources, saved.chains)
        overlay_chains, found = self._overlay_chains_now(session, saved,
                                                         sources)
        if found:
            # before anything is removed, as the next retry may find those
            # files gone. Where it was found, alone: its locator, if it has
            # one, names it already
            saved = dataclasses.replace(saved, **found)
            try:
                save_teardown_inventory(saved,
                                        os.path.dirname(saved.saved_at))
            except OSError as exc:
                raise ProvisionError(
                    f"{saved.vm_name}: could not save what this retry found "
                    f"to its teardown inventory at {saved.saved_at} ({exc}); "
                    f"leaving its storage in place") from exc
        return dataclasses.replace(saved, chains=chains,
                                   overlay_chains=overlay_chains)

    def _overlay_chains_now(self, session, saved: StorageInventory,
                            sources: list[str],
                            ) -> tuple[dict[str, list[str]] | None,
                                       dict[str, object]]:
        """
        The chains of the overlays only *saved*'s snapshots recorded, read
        again, now, for a retry to decide with — or ``None``, which keeps
        everything — and what of them to save.

        A retry decides only with chains read now that agree with those
        saved, which are never rewritten. A teardown removes heads first,
        so what an interruption leaves of a saved chain is its bottom part,
        built as it was: the chain of its topmost layer still there, read
        now, is the saved chain from that layer down. A layer rebased or
        replaced since, or one gone at first (saved as ``[]``) and back, is
        not what was decided with, and what depends on what cannot be told
        again: that is saved, and every retry after keeps everything too,
        should those files go. A chain that cannot be read, or a recorded
        overlay with no chain saved, keeps everything this time. Saved as
        ``None`` (none could be read), nothing was removed, so they are read
        as at capture, all of them still there — and saved, for the retries
        after this one to decide with; unless the overlays themselves could
        not be read at capture, which no retry can do, the domain gone: then
        every retry keeps everything.

        Returns:
            ``(chains, found)``: the chains to decide with, or ``None``; and
            the inventory's fields to save before anything is removed
            (empty: none).
        """
        def changed(reason: str) -> None:
            self.logger.warning(
                f"{saved.vm_name}: {reason}; what depends on what cannot be "
                f"told, so no retry removes anything of it")

        if saved.overlay_chains_changed:
            changed(saved.overlay_chains_changed)
            return None, {}
        known = saved.overlay_chains
        heads = list(dict.fromkeys([
            *snapshot_only_overlays(saved.overlays, sources),
            *(known or {})]))
        if known is None and saved.overlays is None:
            self.logger.warning(
                f"{saved.vm_name}: the overlays its snapshots recorded could "
                f"not be read when the teardown began, and cannot be now, so "
                f"no retry removes anything one of them may be built on")
            return None, {}
        if known is None:
            now = session.backing_chains(heads) if heads else {}
            gone = [head for head in heads if now is not None
                    and head not in now]
            if gone:
                self.logger.warning(
                    f"{saved.vm_name}: {gone[0]}, an overlay a snapshot of it "
                    f"recorded, is gone, and no chain was saved for it")
            if now is None or gone:
                return None, {}
            return now, {"overlay_chains": now}
        chains: dict[str, list[str]] = {}
        unknown = False
        for head in heads:
            if head not in known:
                self.logger.warning(
                    f"{saved.vm_name}: no chain was saved for {head}, an "
                    f"overlay a snapshot of it recorded")
                unknown = True
                continue
            # [] — gone at first: it is read once more, and must be gone
            layers = known[head]
            for index, layer in enumerate(layers or [head]):
                now = session.backing_chains([layer])
                if now is None:
                    unknown = True
                    break
                if layer not in now:
                    continue      # removed since, from the top
                if now[layer] != layers[index:]:
                    built_on = ' -> '.join(now[layer][1:]) or 'nothing'
                    reason = (
                        f"{layer}, of an overlay a snapshot of it recorded, "
                        f"was built on "
                        f"{' -> '.join(layers[index + 1:]) or 'nothing'} "
                        f"when its teardown began, and on {built_on} at a "
                        f"retry" if layers else
                        f"{layer}, an overlay a snapshot of it recorded, was "
                        f"not there when its teardown began, and was built "
                        f"on {built_on} at a retry")
                    changed(reason)
                    return None, {"overlay_chains_changed": reason}
                chains[layer] = now[layer]
                break
        return (None if unknown else chains), {}

    @staticmethod
    def _chains_left(session, chains: dict[str, list[str]] | None,
                     heads: list[str],
                     saved: dict[str, list[str]] | None,
                     ) -> dict[str, list[str]] | None:
        """
        *chains*, as read now, with each of *heads* removed since mapped to
        the chain of the topmost layer of its *saved* one that is still
        there; ``None`` when one cannot be read.
        """
        for head in heads:
            if chains is None:
                break
            if head in chains:
                continue
            for layer in (saved or {}).get(head, [])[1:]:
                below = session.backing_chains([layer])
                if below is None or layer in below:
                    chains = (None if below is None
                              else {**chains, head: below[layer]})
                    break
        return chains

    def _vm_disk_dirs(self,
                      full_vm_name: str,
                      disk_files: list[str]) -> list[str]:
        """
        Return the directories that hold *full_vm_name*'s disk files, as
        libvirt reported them (``virsh domblklist``).

        Used for VMs that no longer appear in conf.yml, whose workdir
        can therefore not be resolved from the config. Falls back to
        every workdir known to the project config when the domain
        cannot be queried (e.g. already undefined) — the boot-disk family
        is found by names anchored at the VM name, so looking in extra
        directories is harmless.

        Args:
            full_vm_name: Full name of the VM.
            disk_files: The sources of its disk devices.
        """
        dirs = {os.path.dirname(path) for path in disk_files}
        if not dirs:
            self.logger.warning(
                f"could not query disk paths for {full_vm_name} from "
                f"libvirt; falling back to all configured workdirs")
            dirs.update(self.collect_workdirs())
        return sorted(dirs)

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

    def _find_existing_project_vms(self) -> list[str]:
        """
        Query libvirt and return the subset of project VM names that
        already exist (in any state).
        """
        expected = self._get_project_vm_names()
        if not expected:
            return []
        if not self._has_libvirt_clusters():
            return []

        result = self._virsh().execute("list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            self.logger.warning("could not query existing VMs via virsh")
            return []

        existing = {
            v.strip() for v in result.stdout.strip().split("\n") if v.strip()
        }
        return [vm for vm in expected if vm in existing]

    def _find_all_existing_project_vms(self) -> list[str]:
        """
        Query libvirt and return ALL VM names that belong to this project
        (match the project prefix), regardless of whether they appear in
        the current config.
        """
        project = self.config.get("project", "")
        prj_prefix = f"bprj__{project}__bprj_"

        if not self._has_libvirt_clusters():
            return []

        result = self._virsh().execute("list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            self.logger.warning("could not query existing VMs via virsh")
            return []

        return [
            v.strip() for v in result.stdout.strip().split("\n")
            if v.strip() and v.strip().startswith(prj_prefix)
        ]

    def _confirm_project_torn_down(self) -> tuple[bool, str]:
        """
        Positively confirm that no libvirt VM of this project is left.

        Fails closed, and is provider-aware: a docker-compose-only project has
        no libvirt domains to look for and must not acquire a libvirt
        dependency, so it confirms immediately. Otherwise the evidence has to
        be a **successful** ``virsh list --all --name`` with no domain
        carrying this project's prefix. A query that could not be answered is
        reported as "not confirmed", never as "nothing left" — the callers use
        this to decide whether it is safe to delete the workspace and forget
        the project, and both are unrecoverable if resources actually survived.

        Returns:
            ``(True, '')`` when the teardown is confirmed complete, otherwise
            ``(False, reason)``.
        """
        if not self._has_libvirt_clusters():
            return True, ''

        result = self._virsh().execute(
            "list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            return False, ("could not query libvirt to confirm the teardown "
                           "completed")

        prj_prefix = f"bprj__{self.config.get('project', '')}__bprj_"
        survivors = sorted(
            v.strip() for v in (result.stdout or "").splitlines()
            if v.strip() and v.strip().startswith(prj_prefix)
        )
        if survivors:
            return False, f"VMs are still defined: {', '.join(survivors)}"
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
        Query libvirt and return a mapping of project VM name -> state string
        for all project VMs that exist.

        State strings are as returned by ``virsh list --all`` — 'running',
        'shut off', 'paused', … — with one addition boxman makes itself: a
        domain libvirt reports as 'shut off' that also holds managed saved
        state is reported as ``'managedsave'``.

        That addition is the whole point. The State column of
        ``virsh list --all`` has no 'saved' value to report, so without the
        second query every saved guest reads as an ordinary cold 'shut off'
        one, and ``up`` boots it from scratch — silently discarding the
        memory image ``down`` had just written (#164 FB-3).

        Returns:
            Dict mapping full VM name to its state, only for VMs that exist.

        Raises:
            ProvisionError: if libvirt cannot be queried. Returning an empty
                mapping used to read as "no VM exists", which sends ``up``
                down the full-provision path against a project whose domains
                are merely unreachable (#164 FB-3).
        """
        expected = set(self._get_project_vm_names())
        if not expected:
            return {}
        if not self._has_libvirt_clusters():
            return {}

        # Use the table output to get both name and state
        result = self._virsh().execute("list", "--all", hide=True, warn=True)
        if not result.ok:
            raise ProvisionError(
                f"could not query VM states via virsh (exit "
                f"{result.return_code}): "
                f"{(result.stderr or '').strip() or 'no error output'}")

        states: dict[str, str] = {}
        for line in result.stdout.strip().splitlines():
            # Skip header and separator lines
            line = line.strip()
            if not line or line.startswith('---') or line.startswith('Id'):
                continue
            # Format: " Id   Name                 State"
            # e.g.  " -    my-vm                shut off"
            #       " 3    my-vm                running"
            parts = line.split(None, 2)
            if len(parts) >= 3:
                vm_name = parts[1]
                vm_state = parts[2].strip()
                if vm_name in expected:
                    states[vm_name] = vm_state

        # Only ask about managed saved state when something is actually shut
        # off — a running or paused domain cannot have a managed save waiting
        # for it, so the extra query would be pure cost.
        if any(state in self._SHUT_OFF_STATES for state in states.values()):
            saved = self._managed_save_domains()
            for vm_name, vm_state in states.items():
                if vm_state in self._SHUT_OFF_STATES and vm_name in saved:
                    states[vm_name] = 'managedsave'

        return states

    def _vm_states_if_known(self) -> dict[str, str] | None:
        """
        :meth:`_get_vm_states`, or None when the states cannot be had.

        For the steps that only need to know which VMs are running -- the
        ssh setup, the wait for addresses -- and must not turn a failed
        query into a failed command: None, logged, leaves them treating
        every VM as running, which is how they behaved before they asked.
        A project without libvirt clusters has no states to ask for, and
        gets None too rather than an empty mapping, which would read as
        "no VM exists".
        """
        if not self._has_libvirt_clusters():
            return None
        try:
            return self._get_vm_states()
        except ProvisionError as exc:
            self.logger.warning(
                f"could not read the VMs' states, so every VM is treated as "
                f"running: {exc}")
            return None

    def _managed_save_domains(self) -> set[str]:
        """
        Names of the domains that currently hold managed saved state.

        One bulk query, not one per VM.

        A failed query raises rather than returning an empty set, because an
        empty set means "nothing is saved" — and acting on that would cold-boot
        a guest whose memory image is sitting on disk. ``virsh list --all
        --managed-save`` would fold this into the first query, but its display
        logic reports a domain whose save-presence probe *failed* as an
        ordinary shut-off one, which is exactly the fail-open answer this
        method exists to avoid (#164 FB-3).
        """
        result = self._virsh().execute(
            "list", "--all", "--with-managed-save", "--name",
            hide=True, warn=True)
        if not result.ok:
            raise ProvisionError(
                f"could not determine which domains hold managed saved state "
                f"(exit {result.return_code}): "
                f"{(result.stderr or '').strip() or 'no error output'}\n"
                f"Refusing to continue: treating this as 'nothing is saved' "
                f"would cold-boot guests whose memory image is on disk.")
        return {
            line.strip() for line in result.stdout.splitlines() if line.strip()
        }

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
        Diff and apply updates to a single existing VM. Runs in its own process.

        Results are put into result_queue as:
            (vm_name, {'status': 'no_change'|'updated'|'needs_restart'|'failed', 'details': str})

        A VM whose drives still hold an install-only medium is mid-install
        (G7), and *allow_restart* does not restart it: its changes are
        applied as without ``--restart`` -- the live ones now, the others
        written to the persistent config for the next boot -- and the skip
        is reported, with the two ways past it. *force_restart* restarts it
        anyway. *install_done*: a dry run's eject pass found the install
        done, so the real run would eject the media before this diff.
        """
        from boxman.providers.libvirt.vm_differ import VMStateDiffer

        prj_name = f'bprj__{self.config["project"]}__bprj'
        full_vm_name = f"{prj_name}_{cluster_name}_{vm_name}"
        workdir = os.path.abspath(os.path.expanduser(cluster.get('workdir', '.')))

        try:
            # every read and change below is the VM's own cluster's session
            session = self.session_for_cluster(cluster_name)
            differ = VMStateDiffer(provider_config=session.provider_config)
            diff = differ.diff_vm(
                domain_name=full_vm_name,
                desired_cpus=vm_info.get('cpus'),
                desired_memory_mb=vm_info.get('memory'),
                desired_disks=vm_info.get('disks'),
                workdir=workdir,
                disk_prefix=full_vm_name,
                desired_max_vcpus=vm_info.get('max_vcpus'),
                desired_max_memory_mb=vm_info.get('max_memory'),
                desired_shared_folders=vm_info.get('shared_folders'),
                desired_cdroms=vm_info.get('cdroms'),
                desired_memballoon=vm_info.get('memballoon'),
            )

            has_changes = (
                diff['cpu_changed'] or
                diff['memory_changed'] or
                diff['max_vcpus_changed'] or
                diff['max_memory_changed'] or
                diff['new_disks'] or
                diff['resize_disks'] or
                diff['new_cdroms'] or
                diff['removed_cdroms'] or
                diff['changed_cdroms'] or
                diff['new_shared_folders'] or
                diff['removed_shared_folders'] or
                diff['changed_shared_folders'] or
                diff['memballoon_changed'] or
                diff['memballoon_restart_pending'] or
                diff['removed_disks'] or
                diff['shared_folders_restart_pending'] or
                diff.get('cdroms_restart_pending')
            )

            # Mid-install: restarting the guest now could restart its
            # installer, or cut a first-boot script short, and nothing has
            # said the install is done. So --restart skips it, and says so.
            installing = ([] if install_done
                          else list(diff.get('install_media_held') or []))
            restart_skipped = bool(allow_restart and installing
                                   and not force_restart)
            restart_forced = bool(allow_restart and installing
                                  and force_restart)
            if restart_skipped:
                allow_restart = False
            skip_reason = (
                f"{vm_name} is still installing (its install-only media in "
                f"{', '.join(installing)} are attached), and update does not "
                f"restart a guest mid-install; re-run with --force-restart to "
                f"restart it anyway, or declare the install done first: "
                f"{self.FINISH_INSTALL.format(vm=f'{cluster_name}_{vm_name}')}")

            # A declaration whose target still holds a different disk that
            # boxman owns is a conflict, not a warning: reconciliation
            # matches the occupant by target, so it would grow the disk the
            # operator renamed away from and report success. Refused before
            # anything is applied -- cpu and memory included (#164 F2
            # review, finding 4).
            if diff['disk_conflicts']:
                # each with why the occupant is not the declaration's disk
                # seen through its own snapshots' overlays, where there is
                # more to say than that it is another file (#294, finding 5)
                detail = '; '.join(
                    f"'{name}' declares target {target}, which still holds "
                    f"{source}" + (f" ({why})" if why else "")
                    for name, target, source, why in diff['disk_conflicts'])
                result_queue.put((vm_name, {
                    'status': 'failed',
                    'details': (
                        f"{detail}. Detach it first, or give the new disk a "
                        f"free target -- nothing was changed")
                }))
                return

            # Reported, never acted on: boxman recorded attaching these but
            # what is at the target now is not what it attached, so it has
            # no basis for detaching it (#164 F2).
            for record, reason in diff['refused_disk_removals']:
                self.logger.warning(
                    f"VM {vm_name}: not detaching '{record.name}' -- {reason}")
            for stray in diff['unowned_disks']:
                if diff['has_disk_records']:
                    self.logger.warning(
                        f"VM {vm_name}: {stray['target']} ({stray['source']}) "
                        f"is attached but neither declared nor recorded by "
                        f"boxman -- leaving it alone")
                else:
                    # No record at all: this domain predates the ownership
                    # metadata. It used to report nothing here, so dropping
                    # a disk from its config looked like a no-op (#164 F2
                    # review).
                    self.logger.warning(
                        f"VM {vm_name}: {stray['target']} ({stray['source']}) "
                        f"is attached but not declared. This VM predates "
                        f"boxman's disk ownership records, so boxman will "
                        f"not detach anything on it. To remove it by hand: "
                        f"{session.virsh_invocation('detach-disk', full_vm_name, stray['target'], config=True)} "
                        f"(the image file is not deleted)")

            if not has_changes:
                self.logger.info(f"VM {vm_name}: no changes detected")
                result_queue.put((vm_name, {'status': 'no_change', 'details': ''}))
                return

            # log the diff
            changes = []
            if diff['cpu_changed']:
                changes.append(
                    f"CPU: {diff['actual_cpus']} -> {diff['desired_cpus']}")
            if diff['memory_changed']:
                changes.append(
                    f"memory: {diff['actual_memory_mb']}M -> {diff['desired_memory_mb']}M")
            if diff['max_vcpus_changed']:
                changes.append(
                    f"max_vcpus: {diff['actual_max_vcpus']} -> {diff['desired_max_vcpus']}")
            if diff['max_memory_changed']:
                changes.append(
                    f"max_memory: {diff['actual_max_memory_mb']}M -> {diff['desired_max_memory_mb']}M")
            if diff['new_disks']:
                names = [d.get('name', '?') for d in diff['new_disks']]
                changes.append(f"new disks: {', '.join(names)}")
            if diff['resize_disks']:
                resizes = [
                    f"{r['target']} {r['current_size_mb']}M->{r['desired_size_mb']}M"
                    for r in diff['resize_disks']
                ]
                changes.append(f"resize disks: {', '.join(resizes)}")
            if diff['removed_disks']:
                names = [f"{r.name} ({r.target})" for r in diff['removed_disks']]
                changes.append(f"detach disks: {', '.join(names)}")
            if diff['new_cdroms']:
                names = [c.get('name', '?') for c in diff['new_cdroms']]
                changes.append(f"new cdroms: {', '.join(names)}")
            if diff['removed_cdroms']:
                targets = [c['target'] for c in diff['removed_cdroms']]
                changes.append(f"remove cdroms: {', '.join(targets)}")
            if diff['changed_cdroms']:
                swaps = [f"{c['target']}->{c['source']}" for c in diff['changed_cdroms']]
                changes.append(f"change cdroms: {', '.join(swaps)}")
            # what an earlier update left for the next boot, less the drives
            # this one changes again
            touched = {c.get('target') for c in (
                diff['new_cdroms'] + diff['removed_cdroms']
                + diff['changed_cdroms'])}
            waiting = [t for t in diff.get('cdroms_pending_targets', ())
                       if t not in touched]
            if waiting:
                changes.append(
                    f"cdroms waiting for a restart: {', '.join(waiting)}")
            if diff['new_shared_folders']:
                names = [f.get('name', '?') for f in diff['new_shared_folders']]
                changes.append(f"new shared folders: {', '.join(names)}")
            if diff['removed_shared_folders']:
                names = [f['name'] for f in diff['removed_shared_folders']]
                changes.append(f"remove shared folders: {', '.join(names)}")
            if diff['changed_shared_folders']:
                names = [f.get('name', '?') for f in diff['changed_shared_folders']]
                changes.append(f"change shared folders: {', '.join(names)}")
            if diff['memballoon_changed']:
                changes.append(
                    f"memballoon: {diff['actual_memballoon']} -> "
                    f"{diff['desired_memballoon']}")
            elif diff['memballoon_restart_pending']:
                changes.append(
                    f"memballoon live state: {diff['live_memballoon']} -> "
                    f"{diff['desired_memballoon']}")
            self.logger.info(f"VM {vm_name}: changes detected: {'; '.join(changes)}")
            if dry_run:
                details = list(changes)
                if restart_skipped:
                    details.append(
                        f"a restart these changes need would be skipped: "
                        f"{skip_reason}")
                elif restart_forced:
                    details.append(
                        f"a restart these changes need would go ahead "
                        f"although {vm_name} is still installing (its "
                        f"install-only media in {', '.join(installing)} are "
                        f"attached): --force-restart")
                result_queue.put((vm_name, {
                    'status': 'dry_run',
                    'details': '; '.join(details)
                }))
                return

            # apply changes
            vm_running = diff['vm_state'] == 'running'
            # A paused guest is active but not running: it cannot be cleanly
            # shut down and restarted, yet a change that needs a restart is
            # just as pending for it.
            vm_active = VMStateDiffer.domain_is_active(diff['vm_state'])
            restart_needed = False
            folders_touched = False
            cdroms_touched = False
            pending_restart = diff['memballoon_restart_pending']

            # CPU / memory / max ceilings
            if (diff['cpu_changed'] or diff['memory_changed'] or
                    diff['max_vcpus_changed'] or diff['max_memory_changed']):
                cpu_mem_result = session.update_vm_cpu_memory(
                    vm_name=full_vm_name,
                    cpus=diff['desired_cpus'] if diff['cpu_changed'] else None,
                    memory_mb=diff['desired_memory_mb'] if diff['memory_changed'] else None,
                    vm_state=diff['vm_state'],
                    actual_cpus=diff['actual_cpus'],
                    actual_memory_mb=diff['actual_memory_mb'],
                    max_vcpus=diff.get('desired_max_vcpus'),
                    max_memory_mb=diff.get('desired_max_memory_mb')
                )
                if not cpu_mem_result['success']:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': 'CPU/memory update failed'
                    }))
                    return
                if cpu_mem_result['restart_needed']:
                    restart_needed = True

            # memballoon (persistent config; the normalized desired state
            # covers both enabling and reconciling back to defaults)
            if diff['memballoon_changed']:
                balloon_ok = session.configure_vm_memballoon(
                    vm_name=full_vm_name, memballoon=diff['desired_memballoon'])
                if not balloon_ok:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': 'memballoon update failed'
                    }))
                    return
                if pending_restart:
                    self.logger.info(
                        f"VM {vm_name}: memballoon changes need a restart to "
                        f"take effect")

            # disks
            #
            # A detach is only ever applied to an inactive domain, because
            # `detach-disk --config` edits the persistent definition and a
            # live guest keeps using the device until it goes down. Three
            # cases (#164 F2 review, amendment 1):
            #
            #   inactive        -> detach now, after the additions succeed
            #   running + --restart -> detach between the shutdown and the
            #                          start, when live IS persistent
            #   paused, or running without --restart -> pending, untouched
            #
            # A paused guest is never shut down for this: it did not ask to
            # be resumed or stopped, and a forced stop is not a clean one.
            detach_plan = diff['removed_disks']
            detach_deferred = None
            detach_offline = bool(detach_plan) and not vm_active
            detach_after_restart = (
                bool(detach_plan) and vm_running and allow_restart)
            if detach_plan and not detach_offline and not detach_after_restart:
                restart_needed = True
            if detach_after_restart:
                restart_needed = True

            if diff['new_disks'] or diff['resize_disks']:
                disk_ok = session.update_vm_disks(
                    vm_name=full_vm_name,
                    new_disks=diff['new_disks'],
                    resize_disks=diff['resize_disks'],
                    workdir=workdir,
                    disk_prefix=full_vm_name,
                    vm_running=vm_running
                )
                if not disk_ok:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': 'disk update failed'
                    }))
                    return

            # Detach last of the disk work, and only if what came before
            # it worked: a removal applied after a failed addition detaches
            # a disk whose replacement never arrived (#164 F2).
            if detach_offline:
                try:
                    outcome = session.remove_vm_disks(
                        full_vm_name, detach_plan)
                except BoxmanError as exc:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': f"disk detach failed: {exc}"
                    }))
                    return
                # A deferral is an ordinary outcome, not a failure: managed
                # saved state means the detach would not reach the guest
                # that is resumed (#164 F2 review round 2, finding 3).
                detach_deferred = (outcome or {}).get('deferred')
                if detach_deferred:
                    restart_needed = True

            # cdroms
            if diff['new_cdroms'] or diff['removed_cdroms'] or diff['changed_cdroms']:
                # Active, not running: a paused guest is still active, and
                # a persistent-only edit would report success while leaving
                # the old media in place until the next boot (#164 FB-5).
                cdrom_ok = session.update_vm_cdroms(
                    vm_name=full_vm_name,
                    new_cdroms=diff['new_cdroms'],
                    removed_cdroms=diff['removed_cdroms'],
                    changed_cdroms=diff['changed_cdroms'],
                    vm_active=vm_active
                )
                if not cdrom_ok:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': 'CDROM update failed'
                    }))
                    return
                cdroms_touched = True

            # shared folders
            if (diff['new_shared_folders'] or diff['removed_shared_folders'] or
                    diff['changed_shared_folders']):
                folder_result = session.update_vm_shared_folders(
                    vm_name=full_vm_name,
                    new_folders=diff['new_shared_folders'],
                    removed_folders=diff['removed_shared_folders'],
                    changed_folders=diff['changed_shared_folders'],
                    vm_running=vm_running
                )
                if not folder_result['success']:
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': 'shared folder update failed'
                    }))
                    return
                # folder_result['restart_needed'] is deliberately not read
                # here; the post-apply probe below is what decides.
                folders_touched = True

            # Decided *after* reconciliation, and able to clear as well as
            # set. The provider's restart_needed describes one operation --
            # a config-only detach reports it even when live and desired
            # both end up empty -- and the differ's flag describes the
            # state before the changes. Neither could say "the live domain
            # now matches", so a successful hot change or a cancellation
            # still reported pending, or power-cycled the guest with
            # --restart (#164 C1 review rounds 2 and 3, findings 5 and 4).
            if vm_active and (folders_touched
                              or diff['shared_folders_restart_pending']):
                if session.shared_folders_pending(
                        full_vm_name, vm_info.get('shared_folders'),
                        vm_active):
                    restart_needed = True
            elif diff['shared_folders_restart_pending'] and not vm_active:
                restart_needed = True

            # CDROMs the same way. libvirt cannot hot-plug or hot-unplug an
            # IDE or SATA drive, so on an active domain a drive is added or
            # removed in the persistent config alone and the guest sees it at
            # its next boot (#222). Asked after the changes: a deferred drive
            # sets the flag, and a pending one dropped from the config again
            # clears it.
            if vm_active and (cdroms_touched
                              or diff.get('cdroms_restart_pending')):
                if session.cdroms_pending(full_vm_name):
                    restart_needed = True

            # Every change that cannot reach a live guest, in one place.
            # memballoon only ever landed in the persistent config, and was
            # reported through a separate branch that the other restart
            # sources bypassed (#164 C1).
            if pending_restart:
                restart_needed = True

            # handle restart if needed
            if restart_needed and vm_running and allow_restart:
                if restart_forced:
                    self.logger.warning(
                        f"VM {vm_name}: restarting it although it is still "
                        f"installing (install-only media in "
                        f"{', '.join(installing)}): --force-restart")
                self.logger.info(
                    f"VM {vm_name}: restarting to apply changes "
                    f"(live max ceiling cannot be raised)")
                # Both calls return a bool and both were dropped, so a
                # guest that never went down was reported "(restarted)"
                # and `update` exited 0 with the restart-only changes not
                # in effect (#164 X3). The shutdown has to be checked
                # first for a second reason: start_vm() on a guest that is
                # still running returns True, so a lost shutdown would
                # hide itself behind a successful start.
                # A detach must never follow a *forced* stop: force_after
                # runs `virsh destroy` on timeout and still reports success,
                # so a guest that did not shut down cleanly would go on to
                # have a disk removed (#164 F2 review, amendment 1).
                if not session.shutdown_and_wait(
                        full_vm_name,
                        force_after=not detach_after_restart):
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': (
                            '; '.join(changes) +
                            ' — applied, but the VM could not be shut down, '
                            'so the changes that need a restart are not in '
                            'effect')
                    }))
                    return
                if detach_after_restart:
                    # The guest is down, so live is persistent; remove_vm_disks
                    # re-verifies both facts before touching anything.
                    try:
                        outcome = session.remove_vm_disks(
                            full_vm_name, detach_plan)
                        detach_deferred = (outcome or {}).get('deferred')
                    except BoxmanError as exc:
                        # start_vm()'s result was discarded and the message
                        # claimed the guest was running again regardless
                        # (#164 F2 review round 2, finding 7).
                        restarted = session.start_vm(full_vm_name)
                        tail = ('the VM was started again' if restarted else
                                'and the VM could not be started again — it '
                                'is still shut off')
                        result_queue.put((vm_name, {
                            'status': 'failed',
                            'details': (
                                f"disk detach failed after shutdown: {exc} — "
                                f"{tail}")
                        }))
                        return
                if not session.start_vm(full_vm_name):
                    result_queue.put((vm_name, {
                        'status': 'failed',
                        'details': (
                            '; '.join(changes) +
                            ' — applied, but the VM did not come back up '
                            'after the restart and is still shut off')
                    }))
                elif detach_deferred:
                    # restarted, but some detaches did not happen
                    result_queue.put((vm_name, {
                        'status': 'needs_restart',
                        'details': ('; '.join(changes) +
                                    f' (restarted) — {detach_deferred}')
                    }))
                else:
                    result_queue.put((vm_name, {
                        'status': 'updated',
                        'details': '; '.join(changes) + ' (restarted)'
                    }))
            elif restart_needed and (vm_active or detach_deferred):
                # Deferred, not skipped: the persistent config already has
                # the change, so it takes effect the next time the guest
                # boots. `update` used to power-cycle a running guest for
                # this without being asked (#164 C1).
                # A deferred *detach* is not a written change waiting for a
                # boot: no detach command ran, so an ordinary reboot leaves
                # the disk attached. Saying otherwise sent the operator to
                # a remedy that does not work (#164 F2 review round 2, 8).
                pending_detach = bool(detach_plan) and not detach_offline
                if pending_detach:
                    if vm_running:
                        tail = (
                            ' — the configuration changes are written and a '
                            'restart applies them, but the disk detach has '
                            'not been performed: re-run update with '
                            '--restart, which shuts the guest down cleanly '
                            'and detaches it')
                    else:
                        tail = (
                            ' — the configuration changes are written, but '
                            'the disk detach has not been performed: it '
                            'needs the guest fully shut down (a paused guest '
                            'is not), then update again')
                else:
                    tail = (
                        ' — written to the persistent config; restart the VM '
                        'to apply them, or re-run update with --restart')
                if detach_deferred:
                    tail = f" — {detach_deferred}"
                if restart_skipped and vm_running:
                    tail = (" — written to the persistent config"
                            + (", but the disk detach has not been performed"
                               if pending_detach else "")
                            + f"; the restart was skipped: {skip_reason}")
                    self.logger.warning(
                        f"VM {vm_name}: restart skipped: {skip_reason}")
                result_queue.put((vm_name, {
                    'status': 'needs_restart',
                    'details': '; '.join(changes) + tail
                }))
            else:
                result_queue.put((vm_name, {
                    'status': 'updated',
                    'details': '; '.join(changes)
                }))

        except Exception as exc:
            self.logger.error(f"VM {vm_name}: update failed: {exc}")
            result_queue.put((vm_name, {
                'status': 'failed',
                'details': str(exc)
            }))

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

        # Before anything is reconciled: `update` can create direct-boot VMs,
        # and its network reconciliation runs before the old validation point,
        # so a bad mac was reported only after the networks had changed
        # (#171 A3).
        self.validate_direct_boot_config()
        self.validate_clone_identity_config()
        self.validate_snapshot_dirs()
        self.validate_guest_os_config()
        # A new VM installed unattended needs its password, its computer
        # name and its answer file now. Checked where it is built, that came
        # after the network reconcile, the template builds and the download
        # of its ISO.
        if any(True for _ in self._answer_targets()):
            self.validate_answer_media(
                set(self._get_project_vm_names())
                - set(self._find_all_existing_project_vms())
                - self._vm_names_left_out())
        dry_run = getattr(cli_args, 'dry_run', False)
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
            self.logger.info("no VMs to add, update, or remove")
            return

        # --- summary ---
        if new_vm_names:
            short = [n.split('_')[-1] for n in sorted(new_vm_names)]
            self.logger.info(f"VM(s) to add: {', '.join(short)}")
        if update_vm_names:
            short = [n.split('_')[-1] for n in sorted(update_vm_names)]
            self.logger.info(f"VM(s) to update: {', '.join(short)}")
        if removed_vm_names:
            short = [n.split('_')[-1] for n in sorted(removed_vm_names)]
            self.logger.info(f"VM(s) to remove: {', '.join(short)}")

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
                self.logger.info("[dry-run] would clone and configure new VMs")
            else:
                # expand any `base_image: oci://…` into implicit templates
                # before resolving/cloning (the clone path needs a VM name).
                self._expand_oci_base_images()
                # ensure templates exist -- cloning from one that failed to
                # build produces VMs whose cloud-init never ran
                if not self.ensure_templates_exist():
                    raise ProvisionError(
                        "aborting: not every template could be created")
                try:
                    self.validate_base_images()
                except ValueError as exc:
                    raise ConfigError(str(exc)) from exc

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
                        # This VM's media could not be resolved. Fail it on
                        # its own rather than aborting the run — one bad ISO
                        # reference should not stop every other VM from
                        # reconciling.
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
                self.logger.info("--- dry-run summary ---")
                for vm_name in dry_run_items:
                    self.logger.info(f"  {vm_name}: {results[vm_name]['details']}")

            if no_change:
                self.logger.info(f"no changes: {', '.join(no_change)}")
            if updated:
                self.logger.info(f"updated: {', '.join(updated)}")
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
                self.logger.info("[dry-run] would destroy the following VMs:")
                for vm_name in sorted(removed_vm_names):
                    self.logger.info(f"  {vm_name}")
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

                short = [n.split('_')[-1] for n in sorted(removed_vm_names)]
                self.logger.info(
                    f"removed {len(removed_vm_names)} VM(s): "
                    f"{', '.join(short)}")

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
                self.setup_ssh_access(fresh=new_vm_names)
            except SSHAccessError as exc:
                update_failures.extend(exc.failures)
            self.connect_info()

        if update_failures:
            raise ProvisionError(
                f"update finished with {len(update_failures)} failure(s): "
                + "; ".join(update_failures))

    ### end update functions ####
