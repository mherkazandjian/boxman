"""
Updating one existing VM: what differs between its domain and its
declaration (the plan, :mod:`~boxman.providers.libvirt.vm_differ`), and the
steps that apply it, each through a member of the VM's session.
"""

from boxman.exceptions import BoxmanError


def update_vm(session, vm_name, full_vm_name, vm_info, workdir,
              finish_install, result_queue, dry_run=False,
              allow_restart=False, force_restart=False,
              install_done=False) -> None:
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

    try:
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
            f"{finish_install}")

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
            session.logger.warning(
                f"VM {vm_name}: not detaching '{record.name}' -- {reason}")
        for stray in diff['unowned_disks']:
            if diff['has_disk_records']:
                session.logger.warning(
                    f"VM {vm_name}: {stray['target']} ({stray['source']}) "
                    f"is attached but neither declared nor recorded by "
                    f"boxman -- leaving it alone")
            else:
                # No record at all: this domain predates the ownership
                # metadata. It used to report nothing here, so dropping
                # a disk from its config looked like a no-op (#164 F2
                # review).
                session.logger.warning(
                    f"VM {vm_name}: {stray['target']} ({stray['source']}) "
                    f"is attached but not declared. This VM predates "
                    f"boxman's disk ownership records, so boxman will "
                    f"not detach anything on it. To remove it by hand: "
                    f"{session.virsh_invocation('detach-disk', full_vm_name, stray['target'], config=True)} "
                    f"(the image file is not deleted)")

        if not has_changes:
            session.logger.info(f"VM {vm_name}: no changes detected")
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
        session.logger.info(f"VM {vm_name}: changes detected: {'; '.join(changes)}")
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
                session.logger.info(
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
                session.logger.warning(
                    f"VM {vm_name}: restarting it although it is still "
                    f"installing (install-only media in "
                    f"{', '.join(installing)}): --force-restart")
            session.logger.info(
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
                session.logger.warning(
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
        session.logger.error(f"VM {vm_name}: update failed: {exc}")
        result_queue.put((vm_name, {
            'status': 'failed',
            'details': str(exc)
        }))
