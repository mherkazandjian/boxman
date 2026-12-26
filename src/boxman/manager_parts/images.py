"""Template, base-image, ISO, and OCI image handling for BoxmanManager."""


import contextlib
import hashlib
import os
import secrets
import shlex
from urllib.parse import urlparse

from boxman.exceptions import (
    BoxmanError,
    ConfigError,
    ProvisionError,
    TemplateError,
)
from boxman.image_cache import ImageCache
from boxman.images.media import (
    INSTALL_ONLY_KEY,
    is_install_only,
    media_path,
)
from boxman.providers import create_session
from boxman.runtime import DEFAULT_RUNTIME, shares_host_filesystem
from boxman.utils.http_download import download_url
from boxman.utils.mac import canonical_mac, is_mac_like
from boxman.utils.shell import run


class ImagesMixin:

    def import_image(self, cli_args) -> None:
        """
        Import an image into the provider's storage.

        :param manager: The instance of the BoxmanManager
        :param cli_args: The parsed arguments from the cli
        """
        # The default session, and rightly: import-image has no project and
        # no cluster. Its one session is built for the provider named with
        # --provider or by the manifest.
        self.provider.import_image(
            manifest_uri=cli_args.manifest_uri,
            vm_name=cli_args.vm_name,
            vm_dir=cli_args.vm_dir,
            manifest_local_path=getattr(cli_args, 'manifest_local_path', None),
        )

    def push_image(self, cli_args) -> None:
        """
        Push a qcow2 image (and optional metadata) to an OCI registry.

        Provider-agnostic — delegates to the ``oras`` CLI. ``self`` is unused
        but kept for signature consistency with the other CLI dispatchers.
        """
        from boxman.images.oci_push import push_oci_image
        try:
            push_oci_image(
                image_ref=cli_args.image_ref,
                qcow2_path=cli_args.qcow2,
                metadata_path=getattr(cli_args, 'metadata', None),
            )
            print(f"successfully pushed image to {cli_args.image_ref}", flush=True)
        except (ValueError, RuntimeError) as exc:
            # exit 2 through the typed boundary, which prints the message --
            # the print here duplicated it
            raise ProvisionError(f"error pushing image: {exc}") from exc

    def inspect_image(self, cli_args) -> None:
        """
        Inspect an OCI image reference: print its manifest summary and, when a
        ``vmimage.json`` sidecar is present, its metadata.

        Provider-agnostic — delegates to the ``oras`` CLI (manifest fetch, no
        full blob download). ``self`` is unused but kept for signature
        consistency with the other CLI dispatchers.
        """
        from boxman.images.oci_pull import (
            format_inspect,
            inspect_oci_image,
        )
        try:
            summary = inspect_oci_image(cli_args.image_ref)
            print(format_inspect(summary), end="", flush=True)
        except (ValueError, RuntimeError) as exc:
            raise ProvisionError(f"error inspecting image: {exc}") from exc

    def pxe_boot(self, cli_args):
        """
        Set boot order to network-first on a VM, start it, optionally wait
        for SSH, and optionally restore the boot order afterwards.

        Designed to be used with a Cobbler PXE provisioning server.

        Only a VM that is shut off is started: a start boots it from the
        network. One in any other state its session can name is not:
        running, paused (``control suspend``: a start is refused), or saved
        (``down``, ``control save``: a start restores its managed save, and
        the system on it comes back). Such a VM is restarted only with
        ``--restart``: its order is set; a paused one is resumed and a saved
        one restored, then it is shut down as ``update --restart`` shuts one
        down (cleanly, forced off after the session's timeout) and started,
        so it boots from the network now. Without the flag, the order is
        set for its next cold boot (libvirt keeps a running domain's boot
        order until then; a reboot inside it does not count), and the
        closing line says so, with the command that boots it from the
        network now. With ``--expected-ip`` and no ``--restart`` such a VM
        is refused before anything is changed: nothing would boot from the
        network, and the ssh that answered would be the system already on
        it.

        Every failure here used to ``return False``, but ``app.py``'s
        dispatch discards the handler's return value, so ``boxman
        pxe-boot`` exited 0 on a failed boot-order change, a VM that
        would not start, and an SSH timeout alike (#164 X3). A failed
        start, or restart, says the state the VM is left in.

        Raises:
            ProvisionError: on any of those, for a VM that could not be
                shut down, restored or started again, and for a VM that is
                not shut off given ``--expected-ip`` without ``--restart``.
        """
        vm_name = cli_args.vm
        # the session of the VM's cluster; a domain the config does not have
        # gets the one the VM clusters share (session_for_vm), not the
        # default session, which may be docker-compose's
        session = self.session_for_vm(vm_name)

        # its state is its session's to say (units): the session of the
        # cluster the config has it in, or of the VM clusters for a domain it
        # does not name, as above. One that cannot say is started as before.
        owner = self._vm_cluster_map().get(vm_name)
        clusters = [owner] if owner is not None else list(self._vm_clusters)
        can_say = bool(clusters) and all(
            self.cluster_can(name, 'units') for name in clusters)

        def state_of() -> str:
            """Its state as virsh lists it, 'managedsave' for a shut-off
            domain holding a managed save, '' for one not listed or when
            its session cannot say."""
            if not can_say:
                return ''
            return session.unit_states([vm_name], managed_save=True).get(
                vm_name, ('', ''))[1]

        def described(state: str) -> str:
            return ("saved (a start would restore its managed save)"
                    if state == 'managedsave' else state)

        def left_in() -> str:
            """What a failure says of the state it is left in. Asked again,
            as it is the outcome; a query that fails does not take the
            place of the failure it would describe."""
            try:
                now = state_of()
            except BoxmanError:
                now = ''
            return (f"it is {described(now)}" if now
                    else "its state could not be read")

        state = state_of()
        # not shut off: a start would not boot it from the network
        booted = bool(state) and state not in self._SHUT_OFF_STATES
        saved = state == 'managedsave'
        what = described(state)
        restart = booted and cli_args.restart
        again = ["boxman", "pxe-boot", "--vm", vm_name]
        if cli_args.expected_ip:
            again += ["--expected-ip", cli_args.expected_ip,
                      "--wait-timeout", str(cli_args.wait_timeout)]
            if cli_args.restore_after:
                again.append("--restore-after")
        boot_now = (f"to boot it from the network now, run "
                    f"'{shlex.join([*again, '--restart'])}'")
        if booted and not restart and cli_args.expected_ip:
            raise ProvisionError(
                f"pxe-boot: vm '{vm_name}' is {what}, and pxe-boot restarts "
                f"it only with --restart, so it would not boot from the "
                f"network and --expected-ip would reach the system already on "
                f"it; nothing was changed: {boot_now}")

        self.logger.info(f"setting boot order to [network, hd] for '{vm_name}'")
        if not session.set_boot_order(vm_name, ['network', 'hd']):
            raise ProvisionError(
                f"pxe-boot: failed to set the boot order for '{vm_name}'")

        if booted and not restart:
            effect = ("at its next cold boot, not when its managed save is "
                      "restored" if saved else
                      "at its next start from shut off, not at a reboot")
            self.logger.status(
                f"pxe-boot: vm '{vm_name}' is {what} and was not restarted: "
                f"its boot order is set to [network, hd], which takes effect "
                f"{effect}; {boot_now}")
            return

        if restart:
            self.logger.info(
                f"restarting VM '{vm_name}' to boot it from the network")
            # brought back first, to be shut down cleanly as a running one
            # is: a paused guest heeds no shutdown, and a saved one is not
            # running. One that will not resume is forced off by the
            # shutdown below once its timeout runs out.
            if state == 'paused':
                session.resume_vm(vm_name)
            elif saved and not session.start_vm(vm_name):
                raise ProvisionError(
                    f"pxe-boot: vm '{vm_name}' holds a managed save that did "
                    f"not restore, so it was not restarted: {left_in()}, its "
                    f"boot order set to [network, hd], which takes effect at "
                    f"its next cold boot")
            # as update --restart shuts one down: cleanly, forced off once
            # the session's timeout runs out. Checked before the start, as
            # start_vm() on a VM still running returns True
            if not session.shutdown_and_wait(vm_name):
                raise ProvisionError(
                    f"pxe-boot: vm '{vm_name}' could not be shut down, so it "
                    f"was not restarted: {left_in()}, its boot order set to "
                    f"[network, hd], which takes effect at its next start "
                    f"from shut off")

        self.logger.info(f"starting VM '{vm_name}'")
        if not session.start_vm(vm_name):
            # it may have started, and come up paused: its state says
            if restart:
                raise ProvisionError(
                    f"pxe-boot: vm '{vm_name}' was shut down to restart it and "
                    f"did not start again: {left_in()}, its boot order set "
                    f"to [network, hd]")
            raise ProvisionError(
                f"pxe-boot: failed to start VM '{vm_name}': {left_in()}")
        # what it did, said once at the end: printed by default
        done = (f"pxe-boot: vm '{vm_name}' set to boot from the network "
                f"([network, hd]) and {'restarted' if restart else 'running'}")

        if cli_args.expected_ip:
            ok = session.wait_for_ssh(
                cli_args.expected_ip,
                timeout=cli_args.wait_timeout,
            )
            if not ok:
                raise ProvisionError(
                    f"pxe-boot: timed out waiting for SSH on '{vm_name}' at "
                    f"{cli_args.expected_ip} after {cli_args.wait_timeout}s; "
                    f"the VM is left booting from the network")
            done += f"; ssh answers at {cli_args.expected_ip}"

            if cli_args.restore_after:
                self.logger.info(
                    f"restoring boot order to [hd] for '{vm_name}'")
                if not session.restore_boot_order(vm_name):
                    raise ProvisionError(
                        f"pxe-boot: could not restore the boot order for "
                        f"'{vm_name}' — it will boot from the network again")
                done += "; boot order back to [hd]"

        self.logger.status(done)

    def create_templates(self, cli_args) -> None:
        """
        Create template VMs from cloud images using cloud-init.

        Reads the ``templates`` section from the project config and creates
        each template VM that doesn't already exist.

        :param cli_args: The parsed arguments from the cli
        """
        requested = None
        if cli_args is not None and hasattr(cli_args, 'template_names') and cli_args.template_names:
            requested = [t.strip() for t in cli_args.template_names.split(',')]

        force = getattr(cli_args, 'force', False) if cli_args is not None else False

        errors: dict[str, TemplateError] = {}
        failed = self._create_templates_impl(
            requested=requested, force=force, errors=errors)
        if failed:
            # the reason goes on the line the run ends with: a cloud-init
            # that was not seen to finish says there which timeout to raise
            named = ", ".join(
                f"{key} ({errors[key]})" if key in errors else key
                for key in failed)
            raise TemplateError(
                f"{len(failed)} template(s) could not be created: {named}"
            ) from next(iter(errors.values()), None)

    def _create_templates_impl(self, requested=None, force=False,
                               errors=None) -> list[str]:
        """
        Internal implementation for creating template VMs.

        Returns:
            The keys of the templates that could not be built. Empty when they
            all succeeded. A caller that ignores this will happily clone from a
            template whose cloud-init never finished.

        Args:
            requested: Optional list of template keys to create (None = all).
            force: If True, recreate existing templates.
            errors: A dict that, when given, is filled with the
                :class:`TemplateError` that failed a template, by its key.
        """
        cache_conf = self.app_config.get('cache', {}) if self.app_config else {}
        image_cache = ImageCache.from_config(cache_conf)

        config = self.config
        templates = config.get('templates', {})

        if not templates:
            self.logger.warning("no templates defined in configuration")
            return []

        #: keys of the templates whose build failed, reported to the caller
        failed: list[str] = []

        # determine provider config — templates are libvirt-only, so the
        # libvirt block is resolved explicitly (app-merged + runtime-injected)
        provider_config = self._libvirt_provider_config()

        self.logger.info(f"resolved provider config for templates: {provider_config}")

        # resolve a workdir for template artifacts
        # Templates must live in a stable location independent of any cluster
        # workdir, so that destroying or cleaning a cluster does not delete
        # the template disk images that other clusters may still reference.
        default_workdir = '~/boxman-templates'

        # the libvirt session the templates are built with
        session = self._template_session(provider_config)

        # --- Pre-check: detect already-existing templates ----------------
        # Ask libvirt once which domains exist; a listing that fails is
        # taken for none, as it always was.
        _existing_vms: set = set()
        try:
            _existing_vms = set(session.unit_names())
        except ProvisionError:
            pass

        # Identify which of the requested templates already exist
        existing_templates: list[str] = []
        templates_to_create: list[str] = []

        for tpl_key, tpl_conf in templates.items():
            if requested and tpl_key not in requested:
                continue
            tpl_name = tpl_conf.get('name', tpl_key)
            if tpl_name in _existing_vms:
                existing_templates.append(tpl_key)
            else:
                templates_to_create.append(tpl_key)

        # If any templates already exist and --force was NOT given, error out.
        if existing_templates and not force:
            names = ", ".join(
                f"'{templates[k].get('name', k)}'" for k in existing_templates
            )
            self.logger.error(
                f"the following template(s) already exist: {names}. "
                f"Use --force to delete and recreate them."
            )
            return list(existing_templates)

        # Merge both lists (existing ones will be force-recreated)
        all_keys = existing_templates + templates_to_create
        # -----------------------------------------------------------------

        for tpl_key in all_keys:
            tpl_conf = templates[tpl_key]

            tpl_name = tpl_conf.get('name', tpl_key)
            image_field = tpl_conf.get('image', '')
            if isinstance(image_field, dict):
                image_path = image_field.get('uri', '')
                image_checksum = image_field.get('checksum', None)
            else:
                image_path = image_field
                image_checksum = None

            # Common typo: 'file' instead of 'image'
            if not image_path and 'file' in tpl_conf:
                image_path = tpl_conf['file']
                self.logger.warning(
                    f"template '{tpl_key}': 'file' is not a valid key, "
                    f"did you mean 'image'? Using '{image_path}' as the image path.")

            tpl_workdir = tpl_conf.get('workdir', default_workdir)

            ct = None
            try:
                ct = self._prepare_template(
                    session, tpl_key, tpl_name, tpl_workdir, tpl_conf,
                    template_name=tpl_name,
                    image_path=image_path,
                    workdir=tpl_workdir,
                    image_checksum=image_checksum,
                    image_cache=image_cache,
                )
                success = ct.create_template(force=force)
            except (ValueError, OSError, TemplateError) as exc:
                # a bad timeout or marker in the template block, a directory
                # that cannot be made usable, a file the build cannot write,
                # a cloud-init that was not seen to finish: this template
                # failed, and the others are still built (#238)
                self.logger.error(f"template '{tpl_key}': {exc}")
                if isinstance(exc, TemplateError) and errors is not None:
                    errors[tpl_key] = exc
                if ct is None and tpl_key in existing_templates:
                    # its build never began, so nothing of it was touched
                    self.logger.error(
                        f"the existing template '{tpl_name}' was left as it "
                        f"was")
                success = False

            if success:
                self.logger.info(f"template '{tpl_key}' created successfully")
            else:
                self.logger.error(f"failed to create template '{tpl_key}'")
                failed.append(tpl_key)

        return failed

    def _template_session(self, provider_config):
        """
        The libvirt session templates are built with, over *provider_config*:
        the block :meth:`_libvirt_provider_config` resolves, which templates
        were always built with. Not a cluster's session: ``create-templates``
        builds none, and a cluster's session lays the project's block over
        the runtime's keys rather than under them.
        """
        session = create_session(
            'libvirt', {**(self.config or {}),
                        'provider': {'libvirt': provider_config}})
        session.project_context = self.project_context()
        return session

    def _prepare_template(self, session, tpl_key: str, tpl_name: str,
                          tpl_workdir: str, entry, **template_kwargs):
        """
        Prepare one template's directories, and return its builder.

        The directories are made usable, never swept: the sweep unlinks a
        foreign-owned ``seed.iso``, which in a template's directory is the
        seed of the template a ``--force`` rebuild must leave whole until
        its replacement is ready (#238 review) -- and the workdir may be
        another template's directory. The build stages its own files and
        moves them over the old ones.
        """
        # Ensure the workdir exists and is writable by the current user.
        # Earlier steps (e.g. docker runtime) may have created it as root.
        # Not swept either: workdirs may nest, so it can be another
        # template's directory (#238 review).
        expanded_workdir = os.path.expanduser(tpl_workdir)
        self._ensure_writable_dir(expanded_workdir, sweep_foreign=False)

        # Also pre-create the template subdirectory that cloudinit.py
        # will use, so it doesn't hit PermissionError.
        template_subdir = os.path.join(expanded_workdir, tpl_name)
        self._ensure_writable_dir(template_subdir, sweep_foreign=False)

        # The seed files are replaced in place, which needs the directory
        # they are in to be writable; one an earlier build left otherwise is
        # repaired, the directory alone, as the sweep used to.
        nocloud = os.path.join(template_subdir, 'nocloud')
        if os.path.isdir(nocloud):
            self._normalize_ownership(nocloud, sweep_foreign=False)

        self.logger.info(f"creating template '{tpl_key}' -> VM name '{tpl_name}'")
        return session.template_builder(entry, **template_kwargs)

    def _ensure_writable_dir(self, path: str,
                             sweep_foreign: bool = True) -> None:
        """
        Ensure *path* exists and is writable by the current user.

        If the directory was created by another user (e.g. root via docker),
        take ownership of **the directory itself** with a non-recursive
        ``sudo chown``.  If ``sudo`` is not available or fails, a clear error
        message is raised.

        When running under a non-local runtime the directory is also
        created inside the container so that commands executed via
        ``docker exec`` can access it.

        Args:
            path: Absolute or user-expandable directory path.
            sweep_foreign: Whether :meth:`_normalize_ownership` may also
                inspect the directory's existing entries. Callers that only
                need the directory to exist and be writable — notably the CLI
                startup pre-create pass — must pass ``False`` so a live
                workdir's contents are never touched.
        """
        path = os.path.expanduser(path)

        if not os.path.exists(path):
            try:
                os.makedirs(path, exist_ok=True)
            except PermissionError:
                # parent dir may be owned by root — try sudo mkdir
                self.logger.warning(
                    f"cannot create '{path}' as current user, "
                    f"trying with sudo...")
                result = run(
                    f"sudo mkdir -p '{path}'", hide=True, warn=True)
                if not result.ok:
                    raise PermissionError(
                        f"failed to create directory '{path}' even with sudo"
                    ) from None
                # fall through to chown below

        # Two failure modes to repair here:
        #   1. The directory itself is not writable by us (e.g. created
        #      as root by docker compose mount).
        #   2. The directory IS writable but holds a stale build artifact
        #      owned by another user (typically root, left over from a
        #      previous docker-runtime run). Tools like `genisoimage`
        #      open their output with O_TRUNC and need write access on
        #      the existing file, not just the parent dir.
        self._normalize_ownership(path, sweep_foreign=sweep_foreign)

        # When the runtime does not see this host's files (docker-compose),
        # also create the directory inside the container so that commands
        # executed via 'docker exec' can write to it.
        if not shares_host_filesystem(self._runtime_name):
            mkdir_cmd = self.runtime_instance.wrap_command(
                f"mkdir -p '{path}'"
            )
            self.logger.info(f"creating directory inside runtime container: {path}")
            result = run(mkdir_cmd, hide=True, warn=True)
            if not result.ok:
                self.logger.warning(
                    f"failed to create '{path}' inside container: "
                    f"{result.stderr.strip()}")

        # Mark the directory as owned by the current runtime so that a
        # later cross-runtime reuse triggers the collision prompt.
        self._write_runtime_sentinel(path, self._runtime_name)

    @staticmethod
    def _is_disposable_artifact(name: str) -> bool:
        """
        True when *name* is a boxman-generated build artifact that the next
        run recreates from scratch.

        Only entries matching this allowlist may be unlinked by the
        foreign-ownership sweep. It is deliberately an allowlist rather than a
        denylist of "precious" extensions: a denylist cannot protect a disk
        that sits inside a foreign-owned *directory*, whereas an allowlist
        preserves everything it does not recognise.

        Args:
            name: Basename of a top-level entry in a workdir.
        """
        return (
            name == 'seed.iso'
            or name.endswith('_seed.iso')
            or name.endswith('.rendered.yml')
        )

    def _take_ownership(self, target: str, my_uid: int, my_gid: int):
        """
        Hand *target* to the current user with a targeted ``sudo chown``.

        Never recursive (``-R`` would rewrite the ownership of every VM disk
        under a workdir) and never dereferences a symlink (``-h``). The path
        is shell-quoted.

        Args:
            target: The single path to chown.
            my_uid: Owning uid to set.
            my_gid: Owning gid to set.

        Returns:
            The command result; ``.ok`` is False when the chown failed.
        """
        result = run(
            f"sudo -n chown -h {my_uid}:{my_gid} {shlex.quote(target)}",
            hide=True, warn=True,
        )
        if not result.ok:
            self.logger.warning(
                f"could not take ownership of '{target}': "
                f"{(result.stderr or '').strip() or '(no stderr)'}")
        return result

    def _normalize_ownership(self, path: str,
                             sweep_foreign: bool = True) -> None:
        """
        Make sure *path* is usable by the current user.

        Two repairs, neither of which may destroy live state:

        1. If the directory itself is not writable by us (typically created
           as root by a docker bind mount), take ownership of **the directory
           only**. Never ``chown -R``: recursing rewrites the ownership of
           every VM disk underneath it.
        2. When *sweep_foreign* is true, scan the top-level entries. A
           foreign-owned entry is unlinked **only** when it is a regular file
           on the disposable-artifact allowlist
           (:meth:`_is_disposable_artifact`) — a stale seed ISO or rendered
           config that the next run regenerates and that tools like
           ``genisoimage`` must be able to truncate (they open their output
           with ``O_TRUNC`` and need write access on the existing file, not
           just on the parent dir). Everything else — VM disks, saved memory
           state, unknown files and **every directory** — is preserved and
           made writable in place with a targeted, non-recursive chown.

        Callers that only need the directory to exist and be writable pass
        ``sweep_foreign=False``. The CLI startup pre-create pass does, so that
        merely running a boxman command can never touch a live workdir's
        contents.

        Args:
            path: Directory to repair.
            sweep_foreign: Whether to inspect the directory's entries at all.

        Raises:
            PermissionError: If the directory itself cannot be made writable.
        """
        my_uid = os.getuid()
        my_gid = os.getgid()

        if not os.access(path, os.W_OK):
            self.logger.info(
                f"taking ownership of the directory '{path}' "
                f"({my_uid}:{my_gid}) — not writable by the current user")
            result = self._take_ownership(path, my_uid, my_gid)
            if not result.ok:
                stderr = (result.stderr or "").strip()
                raise PermissionError(
                    f"could not take ownership of '{path}'.\n"
                    f"sudo chown failed: {stderr or '(no stderr)'}\n"
                    f"\n"
                    f"Run this to fix manually:\n"
                    f"  sudo chown {my_uid}:{my_gid} '{path}'\n"
                    f"\n"
                    f"Do not delete the directory — it may hold this "
                    f"project's VM disks."
                )

        if not sweep_foreign:
            return

        try:
            entries = list(os.scandir(path))
        except OSError as exc:
            self.logger.warning(f"could not inspect '{path}': {exc}")
            return

        for entry in entries:
            try:
                if entry.stat(follow_symlinks=False).st_uid == my_uid:
                    continue
            except OSError:
                # Cannot stat it — treat as foreign, and therefore as
                # something to preserve rather than to remove.
                pass

            # Only a *positively established* regular file may be unlinked.
            # "not a directory" is not enough: it would also unlink a symlink,
            # a fifo or a socket that happens to carry an allowlisted name,
            # and an entry whose kind could not be determined at all.
            try:
                is_regular_file = entry.is_file(follow_symlinks=False)
            except OSError:
                is_regular_file = False   # unknown kind → preserve

            if is_regular_file and self._is_disposable_artifact(entry.name):
                try:
                    os.unlink(entry.path)
                    self.logger.info(
                        f"removed stale foreign-owned build artifact: "
                        f"{entry.path}")
                    continue
                except OSError as exc:
                    self.logger.warning(
                        f"could not remove stale artifact "
                        f"{entry.path}: {exc}")

            # Preserved: VM disks, saved state, unknown files, directories.
            # Repair ownership in place so it stays usable; a failure here is
            # not fatal — the entry is left intact either way.
            self._take_ownership(entry.path, my_uid, my_gid)

    @staticmethod
    def _is_diskless_boot(vm_info: dict) -> bool:
        """True if a VM boots from network (PXE) or cdrom (ISO).

        Such VMs are created directly via ``virt-install`` and need no
        ``base_image`` to clone from.
        """
        boot_order = vm_info.get('boot_order', ['hd'])
        return bool(boot_order) and boot_order[0] in ('network', 'cdrom')

    @staticmethod
    def _validate_cdrom_boot(vm_info: dict, iso_names: set) -> tuple[bool, str]:
        """Validate an ISO-boot VM's ``cdroms:`` up front.

        Returns ``(ok, reason)``. An ISO-boot VM must declare a first cdrom that
        either references a known ``isos:`` entry or carries an explicit local
        ``source:``. A source wins over a name, which is then only a label,
        as :meth:`_inject_resolved_iso` reads the entry: looked at first, the
        name refused the documented ``{name: installer, source: ...}``.
        """
        cdroms = vm_info.get('cdroms')
        if not cdroms:
            return False, "boot_order starts with 'cdrom' but no 'cdroms:' are defined"
        first = cdroms[0]
        if isinstance(first, dict) and first.get('source'):
            return True, ""  # explicit local source, nothing to resolve
        if isinstance(first, str):
            name = first
        elif isinstance(first, dict) and first.get('name'):
            name = first['name']
        else:
            return False, f"first cdroms entry {first!r} has neither a name nor a source"
        if name not in iso_names:
            return False, f"cdroms references unknown iso '{name}' (declare it under isos:)"
        return True, ""

    @classmethod
    def _validate_direct_boot_networks(cls, vm_info: dict, loc: str,
                                       seen_macs: dict,
                                       adapter_macs: dict | None = None) -> list[str]:
        """Validate a direct-boot VM's ``networks:`` list; returns reasons.

        Entries are bare names or ``{name, mac}`` mappings. A ``mac`` must be
        well-formed and unique across the project's direct-boot VMs — the NIC
        is created by ``virt-install`` with exactly that address, so a typo or
        a duplicate would otherwise surface only as a DHCP reservation that
        never matches. ``seen_macs`` maps mac -> location and is shared across
        the VMs of one validation pass.
        """
        networks = vm_info.get('networks')
        # Omitted or null means "nothing declared", which legitimately falls
        # back to libvirt's `default` network. An empty list means the same.
        # What is refused below is a reference that was *declared* and cannot
        # resolve -- the same rule the compose provider follows (#164 NET-C1).
        if networks is None:
            return []
        if not isinstance(networks, list):
            return ["'networks:' must be a list of names or {name, mac} mappings"]
        adapter_macs = adapter_macs or {}
        reasons = []
        for entry in networks:
            if isinstance(entry, str):
                # A blank string passed silently, was skipped at resolution
                # time, and left the VM on libvirt's `default` network with
                # nothing reported (#171 A4).
                if not entry.strip():
                    reasons.append(
                        "networks entry is blank; remove it, or name a network "
                        "(an omitted 'networks:' is what selects the default)")
                continue
            if not isinstance(entry, dict) or not str(entry.get('name') or '').strip():
                reasons.append(f"networks entry {entry!r} has no 'name'")
                continue
            mac = entry.get('mac')
            if mac is None:
                continue
            if not is_mac_like(mac):
                reasons.append(
                    f"network '{entry['name']}' has an invalid mac {mac!r}")
                continue
            # Canonical, so `52:54:0:c:1:1` and `52:54:00:0c:01:01` are one key
            # rather than two that both reach virt-install (#171 A1).
            mac_s = canonical_mac(mac)
            if mac_s in seen_macs:
                reasons.append(
                    f"network '{entry['name']}' mac {mac_s} is already used "
                    f"by {seen_macs[mac_s]}")
                continue
            if mac_s in adapter_macs:
                reasons.append(
                    f"network '{entry['name']}' mac {mac_s} is already used "
                    f"by {adapter_macs[mac_s]}")
                continue
            seen_macs[mac_s] = loc
        return reasons

    def _iso_shape_problems(self) -> list[str]:
        """
        The ``isos:`` / ``cdroms:`` shapes no code path can use.

        Everything downstream assumes ``isos:`` is a mapping and each VM's
        ``cdroms:`` a list. A list-shaped ``isos:`` or a scalar ``cdroms:``
        made them raise AttributeError/TypeError, which ``main()`` shows as a
        traceback and exit 1 -- after templates were built and, in ``update``,
        networks reconciled. The entries themselves are left to the existing
        checks, which already report them as config errors.
        """
        problems = []
        isos_conf = self.config.get('isos')
        if isos_conf and not isinstance(isos_conf, dict):
            problems.append(
                "'isos:' must be a mapping of <name>: {uri: ..., checksum: ...}, "
                f"got {type(isos_conf).__name__}")
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                cdroms = vm_info.get('cdroms')
                if cdroms is not None and not isinstance(cdroms, list):
                    problems.append(
                        f"{cluster_name}.vms.{vm_name}: 'cdroms:' must be a list, "
                        f"got {type(cdroms).__name__}")
                    continue
                problems.extend(self._install_only_problems(
                    f"{cluster_name}.vms.{vm_name}", vm_info))
        return problems

    @staticmethod
    def _install_only_problems(loc: str, vm_info: dict) -> list[str]:
        """
        The ``install_only`` keys of one VM's ``cdroms:`` that cannot work.

        Only an ISO-boot VM has an install for a medium to belong to: its
        cdroms reach virt-install with the boot ISO, and its installed
        system is what ends their life. A cloned VM gets its cdroms from the
        configure step and boots a finished system, so the key would mean
        nothing there, silently. A value other than a boolean is a typo
        (``install_only: yes`` is a boolean in YAML; ``'yes'`` is not).
        """
        problems = []
        boot_order = vm_info.get('boot_order') or ['hd']
        iso_boot = boot_order[0] == 'cdrom'
        for i, entry in enumerate(vm_info.get('cdroms') or []):
            if not isinstance(entry, dict) or INSTALL_ONLY_KEY not in entry:
                continue
            value = entry[INSTALL_ONLY_KEY]
            label = entry.get('name') or entry.get('source') or f"#{i + 1}"
            if not isinstance(value, bool):
                problems.append(
                    f"{loc}: cdrom '{label}' has install_only: {value!r}; it "
                    f"must be true or false")
            elif value and not iso_boot:
                problems.append(
                    f"{loc}: cdrom '{label}' is install_only, but the VM does "
                    f"not boot from an ISO (boot_order starting with cdrom); "
                    f"only an ISO-boot VM has an install for it to belong to")
        return problems

    def _network_adapter_problems(self) -> list[str]:
        """
        The ``network_adapters`` entries no VM can be given, each naming its
        VM and adapter.

        An adapter is attached to the network its ``network_source`` names,
        and there is no network to fall back on. One without it passed every
        check, and each VM it was on failed with a ``KeyError`` once it had
        been cloned. ``link_state`` may be left out: the link is then up.
        Given, it is what libvirt's ``<link state=…>`` takes, ``up`` or
        ``down``: any other value (a typo, a YAML ``on``) passed every check
        and failed each VM's ``attach-device`` after its clone.
        """
        link_states = ('up', 'down')
        problems = []
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                adapters = (vm_info or {}).get('network_adapters')
                if adapters is None:
                    continue
                loc = f"{cluster_name}.vms.{vm_name}.network_adapters"
                if not isinstance(adapters, list):
                    problems.append(
                        f"{loc} must be a list of adapters, "
                        f"got {type(adapters).__name__}")
                    continue
                for i, adapter in enumerate(adapters):
                    where = f"{loc}[{i}]"
                    if not isinstance(adapter, dict):
                        problems.append(
                            f"{where} must be a mapping with a "
                            f"network_source, got {adapter!r}")
                        continue
                    if adapter.get('name'):
                        where += f" ('{adapter['name']}')"
                    if ('link_state' in adapter
                            and adapter['link_state'] not in link_states):
                        problems.append(
                            f"{where} has link_state "
                            f"{adapter['link_state']!r}; it must be 'up' or "
                            f"'down'")
                    source = adapter.get('network_source')
                    if isinstance(source, str) and source.strip():
                        continue
                    if source not in (None, '') and not isinstance(source, str):
                        problems.append(
                            f"{where} has network_source {source!r}, which "
                            f"is not a network's name")
                        continue
                    problems.append(
                        f"{where} has no network_source, the network it "
                        f"attaches to"
                        + (" (the key is network_source, not network)"
                           if 'network' in adapter else ""))
        return problems

    def validate_direct_boot_config(self) -> None:
        """
        Check what can be checked from the configuration alone, before the
        command does anything.

        The direct-boot network and mac rules need no filesystem, no libvirt
        and no templates, yet they only ran from :meth:`validate_base_images`,
        which sat after template creation -- and in ``update`` after the
        networks had been reconciled. So a typo'd mac was reported only once a
        template had been built or a network changed, and "exit 2 before any
        virt-install" held solely for a project that needed no template work
        (#171 A3).

        Every VM's ``network_adapters`` are checked here too: an adapter
        without a ``network_source`` used to fail its VM after the clone.

        Raises:
            ConfigError: naming every offending VM at once.
        """
        shape = self._iso_shape_problems()
        if shape:
            raise ConfigError("invalid ISO configuration: " + "; ".join(shape))

        adapters = self._network_adapter_problems()
        if adapters:
            raise ConfigError(
                "invalid network adapter configuration: " + "; ".join(adapters))

        bad = []
        adapter_macs = self._adapter_mac_index()
        seen_macs: dict[str, str] = {}
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                boot_order = vm_info.get('boot_order', ['hd'])
                if (boot_order[0] if boot_order else 'hd') not in ('cdrom', 'network'):
                    continue
                loc = f"{cluster_name}.vms.{vm_name}"
                for reason in self._validate_direct_boot_networks(
                        vm_info, loc, seen_macs, adapter_macs):
                    bad.append(f"{loc} ({reason})")
        if bad:
            raise ConfigError(
                "invalid direct-boot network configuration: " + ", ".join(bad))

    def _adapter_mac_index(self) -> dict[str, str]:
        """Canonical ``network_adapters[].mac`` -> where it was declared.

        Built in one pass over every VM before the per-VM checks, so a pin is
        caught whichever side is declared first (#171 A2).

        Adapter MACs are indexed only to compare against direct-boot pins.
        Two adapters sharing an address is *not* reported: adapters on separate
        isolated L2s may legitimately do so, and prohibiting it project-wide
        would refuse configurations well outside what this validation is for.
        """
        index: dict[str, str] = {}
        for cluster_name, cluster in (self.config.get('clusters') or {}).items():
            for vm_name, vm_info in (cluster.get('vms') or {}).items():
                for i, adapter in enumerate(vm_info.get('network_adapters') or []):
                    if not isinstance(adapter, dict):
                        continue
                    mac = adapter.get('mac')
                    if mac and is_mac_like(mac):
                        index.setdefault(
                            canonical_mac(mac),
                            f"{cluster_name}.vms.{vm_name}.network_adapters[{i}]")
        return index

    def validate_base_images(self) -> None:
        """
        Validate VM boot configuration up front, before any parallel cloning.

        - ``hd``-boot VMs (the default) must have a ``base_image`` — from the VM
          or inherited from the cluster.
        - ``cdrom``-boot (ISO) VMs must declare a valid ``cdroms:`` entry
          referencing a known ``isos:`` entry (or an explicit ``source:``).
        - ``network``-boot (PXE) VMs need neither.
        - direct-boot (``cdrom``/``network``) VMs may pin a NIC ``mac`` under
          ``networks:``; it must be well-formed and unique.

        Configuration only: an ``oci://`` value, or a template's name, is a
        ``base_image`` as written, before it is pulled or built. So it is
        one of ``provision``'s and ``update``'s checks
        (:meth:`provision_checks`, :meth:`update_checks`), made before the
        runtime is started; ``update``'s for every VM, as its other checks
        are, not only the ones it adds.

        Raises ``ValueError`` aggregating every problem found.
        """
        iso_names = set((self.config.get('isos') or {}).keys())
        missing = []
        invalid = []
        bad_networks = []
        seen_macs: dict[str, str] = {}
        adapter_macs = self._adapter_mac_index()
        for cluster_name, cluster in self.config.get('clusters', {}).items():
            cluster_base = cluster.get('base_image', '')
            for vm_name, vm_info in cluster.get('vms', {}).items():
                loc = f"{cluster_name}.vms.{vm_name}"
                boot_order = vm_info.get('boot_order', ['hd'])
                first_boot = boot_order[0] if boot_order else 'hd'
                if first_boot in ('cdrom', 'network'):
                    for reason in self._validate_direct_boot_networks(
                            vm_info, loc, seen_macs, adapter_macs):
                        bad_networks.append(f"{loc} ({reason})")
                if first_boot == 'cdrom':
                    ok, reason = self._validate_cdrom_boot(vm_info, iso_names)
                    if not ok:
                        invalid.append(f"{loc} ({reason})")
                    continue
                if first_boot == 'network':
                    continue  # PXE boot needs no base_image
                if not vm_info.get('base_image') and not cluster_base:
                    missing.append(loc)
        errors = []
        if missing:
            errors.append(
                "the following VM(s) have no base_image (set it at the cluster "
                f"or VM level): {', '.join(missing)}")
        if invalid:
            errors.append(
                "the following ISO-boot VM(s) have an invalid 'cdroms:' "
                f"configuration: {', '.join(invalid)}")
        if bad_networks:
            errors.append(
                "the following direct-boot VM(s) have an invalid 'networks:' "
                f"configuration: {', '.join(bad_networks)}")
        if errors:
            raise ValueError("; ".join(errors))

    @staticmethod
    def _oci_template_name(image_ref: str) -> str:
        """Derive a deterministic, libvirt-safe template VM name from an OCI ref.

        e.g. ``oci://registry.example.com/boxman/ubuntu-24.04:latest`` ->
        ``boxman-oci-ubuntu-24.04-latest-<8 hex>``. The hash keeps distinct refs
        that share a tag/name from colliding.
        """
        from boxman.images.oci_pull import _strip_scheme
        ref = _strip_scheme(image_ref)
        digest = hashlib.sha256(ref.encode('utf-8')).hexdigest()[:8]
        readable = ref.rsplit('/', 1)[-1]  # e.g. 'ubuntu-24.04:latest'
        safe = "".join(c if (c.isalnum() or c in '._-') else '-' for c in readable)
        safe = safe.strip('-.') or 'image'
        return f"boxman-oci-{safe}-{digest}"

    def _expand_oci_base_images(self) -> None:
        """Expand ``base_image: oci://…`` references into implicit templates.

        The clone path can only clone an existing libvirt VM by name, so a direct
        ``oci://`` base image cannot be cloned as-is. For each unique OCI ref found
        in a cluster- or VM-level ``base_image``, synthesize a ``templates`` entry
        that pulls the qcow2 from the registry (via the ``oci://`` template-image
        path) and rewrite the ``base_image`` to that template's name. The existing
        :meth:`ensure_templates_exist` + clone pipeline then handles the rest.

        Idempotent: repeated refs map to the same template; non-OCI base images
        are left untouched. Templates synthesized here specify no explicit
        cloud-init, so the template build applies boxman's DEFAULT cloud-init
        (default user, networking) — the pulled image should therefore be a
        cloud-init-enabled cloud image. Use an explicit ``templates`` entry with
        ``image.uri: oci://…`` when you need custom cloud-init.
        """
        clusters = self.config.get('clusters', {})
        if not clusters:
            return

        templates = self.config.setdefault('templates', {})
        ref_to_name: dict[str, str] = {}

        def _resolve(base_image):
            if not isinstance(base_image, str) or not base_image.startswith('oci://'):
                return base_image
            tpl_name = ref_to_name.get(base_image)
            if tpl_name is None:
                tpl_name = self._oci_template_name(base_image)
                ref_to_name[base_image] = tpl_name
                if tpl_name not in templates:
                    templates[tpl_name] = {
                        'name': tpl_name,
                        'image': {'uri': base_image},
                    }
                    self.logger.info(
                        f"expanded base_image '{base_image}' -> "
                        f"implicit template '{tpl_name}'")
            return tpl_name

        for cluster in clusters.values():
            if 'base_image' in cluster:
                cluster['base_image'] = _resolve(cluster.get('base_image'))
            for vm_info in cluster.get('vms', {}).values():
                if 'base_image' in vm_info:
                    vm_info['base_image'] = _resolve(vm_info.get('base_image'))

    def _download_iso(self, url: str, dst_path: str) -> bool:
        """Download an ISO from a URL with curl, falling back to urllib.

        Thin wrapper over :func:`boxman.utils.http_download.download_url`
        (which shell-quotes URL/destination and uses ``curl --fail`` so an
        HTTP 4xx/5xx error page is not accepted as a valid ISO).
        """
        self.logger.info(f"downloading ISO {url} -> {dst_path}")
        if download_url(url, dst_path):
            return True
        self.logger.error(f"failed to download ISO from {url}")
        return False

    @staticmethod
    def _iso_cache_filename(name: str, uri: str) -> str:
        """Collision-free cache filename for an ISO.

        Factory ISOs frequently share a basename (e.g. ``metal-amd64.iso``),
        which would collide in the basename-keyed cache; disambiguate with the
        declared iso name plus a short hash of the URI.
        """
        base = os.path.basename(urlparse(uri).path)
        ext = os.path.splitext(base)[1] or ".iso"
        safe = "".join(
            c if (c.isalnum() or c in "._-") else "-" for c in str(name)
        ).strip("-.") or "iso"
        digest = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]
        return f"{safe}-{digest}{ext}"

    @staticmethod
    def _cdrom_iso_names(vm_info: dict,
                         install_only: bool | None = None) -> set[str]:
        """
        The ``isos:`` names a VM's ``cdroms:`` still needs looked up.

        An entry carrying an explicit ``source`` needs nothing: the source
        wins and the name, if any, is only a label.

        Args:
            install_only: None for every entry; True or False for only the
                entries that are, or are not, marked ``install_only``.
        """
        names: set = set()
        for entry in (vm_info.get("cdroms") or []):
            if (install_only is not None
                    and is_install_only(entry) != install_only):
                continue
            if isinstance(entry, str):
                names.add(entry)
            elif (isinstance(entry, dict) and not entry.get("source")
                    and entry.get("name")):
                names.add(entry["name"])
        return names

    def _iso_cache_path(self, name: str) -> str | None:
        """
        Where the ``isos:`` entry *name* is cached, whether or not it is
        there: no lookup, no checksum, no download. None for a name that is
        not declared, or declared without a ``uri``.
        """
        isos_conf = (self.config or {}).get("isos") or {}
        iso_conf = isos_conf.get(name) if isinstance(isos_conf, dict) else None
        if not isinstance(iso_conf, dict) or not iso_conf.get("uri"):
            return None
        uri = iso_conf["uri"]
        cache = ImageCache.from_config((self.app_config or {}).get("cache", {}))
        return cache.cache_path_for(
            uri, filename=self._iso_cache_filename(name, uri))

    def _install_only_sources(self, vm_info: dict) -> set[str]:
        """
        The media paths of a VM's ``install_only`` cdroms (G7).

        Computed, never fetched or verified: they are only looked for among
        the drives of a domain that already exists, to eject them or to
        leave them out of a comparison. An install-only ISO that has since
        left the cache must not be downloaded for that, and the checksum of
        a 5 GB installer is not worth reading on every ``up``.
        """
        sources: set = set()
        for entry in (vm_info.get("cdroms") or []):
            if not is_install_only(entry):
                continue
            source = entry.get("source")
            if not source and entry.get("name"):
                source = self._iso_cache_path(entry["name"])
            if source:
                sources.add(media_path(source))
        return sources

    def _iso_paths_from_cache(
        self, names: set[str]
    ) -> tuple[dict[str, str], dict[str, str], set]:
        """
        Local paths for the named ISOs, fetching nothing.

        Returns ``(paths, errors, missing)``: iso name -> local path for those
        present and verified, iso name -> reason for those that are not, and
        the subset that is simply absent from the cache. ``missing`` is
        separated out because it is the only condition a caller can fix by
        downloading — a checksum mismatch must never be "fixed" by fetching
        over the file (#164 FB-5).

        ``update`` reconciles VMs that already exist, so it must be able to
        answer "where is this ISO" without the side effects of
        :meth:`_resolve_isos`, which downloads, writes to the cache, and
        deletes a file whose checksum does not match. Running those from a
        diff would make ``--dry-run`` mutate the cache and would fetch media
        for a VM whose CPU count was the only thing that changed
        (#164 FB-5).

        The declared checksum is still enforced. Computing a cache path does
        not establish that the file sitting at it is the right one, and
        dropping the check here would quietly remove verification from every
        media update.
        """
        isos_conf = (self.config or {}).get("isos") or {}
        if not isinstance(isos_conf, dict):
            raise ConfigError(
                "'isos:' must be a mapping of <name>: {uri: ..., checksum: "
                "...}, got " + type(isos_conf).__name__)

        cache = ImageCache.from_config((self.app_config or {}).get("cache", {}))

        paths: dict[str, str] = {}
        errors: dict[str, str] = {}
        missing: set = set()
        for name in sorted(names):
            iso_conf = isos_conf.get(name)
            if not isinstance(iso_conf, dict):
                errors[name] = (
                    f"iso '{name}' is not declared in the 'isos:' section")
                continue
            uri = iso_conf.get("uri")
            if not uri:
                errors[name] = f"iso '{name}' has no 'uri'"
                continue

            local_path = cache.cache_path_for(
                uri, filename=self._iso_cache_filename(name, uri))
            if not os.path.isfile(local_path):
                missing.add(name)
                errors[name] = (
                    f"iso '{name}' is not in the cache ({local_path})")
                continue

            checksum = iso_conf.get("checksum")
            if checksum:
                # verify_checksum raises for a malformed spec or an unknown
                # algorithm; that has to fail this VM, not the whole run.
                try:
                    verified = ImageCache.verify_checksum(local_path, checksum)
                except (ValueError, OSError) as exc:
                    errors[name] = f"iso '{name}' checksum could not be "\
                                   f"checked: {exc}"
                    continue
                if not verified:
                    # Deliberately no eviction: this path is read-only, and
                    # deleting the file would turn a diff into a mutation.
                    errors[name] = (
                        f"iso '{name}' does not match its declared checksum "
                        f"({local_path})")
                    continue

            paths[name] = local_path

        return paths, errors, missing

    def _fetch_missing_isos(
        self, names: set
    ) -> tuple[dict[str, str], dict[str, str]]:
        """
        Download the named ISOs one at a time, aggregating failures.

        Only ever called for media that is genuinely *absent*. Re-downloading
        over a file that already exists is how an ISO a running guest has
        open gets truncated: the downloader writes straight to the cache path
        (#164 FB-5).

        Failures are collected per ISO rather than raised, so one bad
        reference fails its own VM instead of the whole update.
        """
        paths: dict[str, str] = {}
        errors: dict[str, str] = {}
        for name in sorted(names):
            try:
                paths.update(self._resolve_isos({name}))
            except (ValueError, RuntimeError, OSError, BoxmanError) as exc:
                errors[name] = str(exc)
        return paths, errors

    def _normalize_cdroms_for_update(
        self, full_vm_names: set, allow_fetch: bool = True
    ) -> dict[str, str]:
        """
        Resolve ``cdroms:`` to local paths for the VMs about to be diffed.

        This is the pure half of :meth:`_resolve_iso_config`: it rewrites the
        declared entries in place so the differ sees a real source, and it
        downloads nothing.

        Without it, an ``update`` where no VM is new never resolved media at
        all — ``_resolve_iso_config()`` is only reached from the clone path —
        so the differ received ``{name: <iso>}`` with no source, mapped it to
        ``os.path.abspath('')``, and detached the guest's install ISO
        (#164 FB-5).

        Returns:
            full VM name -> reason, for the VMs whose media could not be
            resolved. Those fail individually; the rest of the update runs,
            matching how every other per-VM failure behaves.
        """
        prj_name = f'bprj__{self.config["project"]}__bprj'

        targets = []
        wanted: set = set()
        for cluster_name, cluster in self._vm_clusters.items():
            for vm_name, vm_info in (cluster.get("vms") or {}).items():
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full not in full_vm_names:
                    continue
                if not (vm_info.get("cdroms") or []):
                    continue
                # Install-only media are never compared (G7), so nothing is
                # verified or fetched for them: their path is enough to
                # recognise the drive that still holds one.
                needed = self._cdrom_iso_names(vm_info, install_only=False)
                targets.append((cluster, vm_name, vm_info, full, needed))
                wanted |= needed

        if not targets:
            return {}

        paths, iso_errors, missing = self._iso_paths_from_cache(wanted)

        if missing:
            if allow_fetch:
                # `update` is the only non-destructive way to give an existing
                # VM media it does not have yet: neither `up` nor anything
                # else resolves cdroms for a VM that already exists. Refusing
                # to fetch here made a perfectly ordinary declaration —
                # "attach this ISO to this VM" — impossible to satisfy
                # (#164 FB-5).
                fetched, fetch_errors = self._fetch_missing_isos(missing)
                paths.update(fetched)
                for name in fetched:
                    iso_errors.pop(name, None)
                iso_errors.update(fetch_errors)
            else:
                for name in sorted(missing):
                    iso_errors[name] = (
                        f"iso '{name}' is not in the cache; this run would "
                        f"download it (skipped for --dry-run)")

        failures: dict[str, str] = {}
        for cluster, vm_name, vm_info, full, needed in targets:
            reasons = [
                iso_errors.get(
                    name, f"iso '{name}' is not declared in the 'isos:' section")
                for name in sorted(needed) if name not in paths
            ]
            install_paths = {}
            for name in self._cdrom_iso_names(vm_info, install_only=True):
                path = self._iso_cache_path(name)
                if path is None:
                    reasons.append(
                        f"iso '{name}' is not declared in the 'isos:' section")
                else:
                    install_paths[name] = path
            if reasons:
                failures[full] = "; ".join(reasons)
                continue
            try:
                cluster["vms"][vm_name] = self._inject_resolved_iso(
                    vm_info, {**install_paths, **paths})
            except ValueError as exc:
                # _inject_resolved_iso raises a bare ValueError for a
                # malformed entry; it escapes _update_single_vm now that
                # resolution happens outside the workers.
                failures[full] = str(exc)

        return failures

    def _refuse_iso_boot_under_container_runtime(self) -> None:
        """Raise :class:`ConfigError` unless the runtime sees this host's
        files, which only the ``local`` one does.

        ISO boot needs the file visible to the in-container virt-install; the
        host cache dir is not bind-mounted under a containerized runtime.
        """
        runtime_name = (getattr(self, "_runtime_name", DEFAULT_RUNTIME)
                        or DEFAULT_RUNTIME)
        if not shares_host_filesystem(runtime_name):
            raise ConfigError(
                f"ISO boot ('isos:') is not yet supported under the "
                f"'{runtime_name}' runtime; use the local runtime "
                f"(the downloaded ISO is not visible inside the libvirt container)."
            )

    def validate_iso_runtime(self) -> None:
        """
        Refuse a VM that boots from an ``isos:`` entry under a containerized
        runtime, before the command does anything.

        :meth:`_resolve_isos` refuses the same thing, but ``provision`` and
        ``update`` only reach it as they clone a VM -- after templates were
        built and networks defined -- and ``update`` for a VM already there
        as that VM's failure. Applies the same filter: only ``isos:`` entries
        some VM's ``cdroms:`` names.

        Raises:
            ConfigError: the runtime is not ``local`` and a VM names one.
        """
        isos_conf = self.config.get("isos") or {}
        if not isinstance(isos_conf, dict):
            return  # validate_direct_boot_config reports the shape
        needed: set = set()
        for cluster in (self.config.get("clusters") or {}).values():
            for vm_info in (cluster.get("vms") or {}).values():
                if isinstance(vm_info.get("cdroms") or [], list):
                    needed |= self._cdrom_iso_names(vm_info)
        if needed & isos_conf.keys():
            self._refuse_iso_boot_under_container_runtime()

    def validate_cdroms(self) -> None:
        """
        Refuse a ``cdroms:`` entry that names no ``isos:`` entry, or one
        that gives no ``uri``, before the command does anything, for every
        VM.

        Each entry is read as :meth:`_inject_resolved_iso` reads it: a
        ``source:`` is the medium (a name beside it is a label), and
        anything else names an ``isos:`` entry, a mapping with a ``uri``
        (:meth:`_resolve_isos`, :meth:`_iso_paths_from_cache`). Only the
        name of an ISO boot's first entry was checked up front
        (:meth:`validate_base_images`, which comes first and says it in the
        boot's words). Any other entry -- a cloned VM's, an ISO boot's
        second -- and an ``isos:`` entry with no ``uri`` were met as the VM
        was made (:meth:`_resolve_iso_config`): by ``provision`` once the project
        was registered, so the corrected provision needed ``--force``; by
        ``update`` once the networks were reconciled, as that VM's failure
        for one already there, and not by a dry run. Configuration only:
        whether a source is there, or an ISO can be fetched, is the host's
        to say.

        Raises:
            ConfigError: naming each VM and entry.
        """
        isos_conf = self.config.get("isos") or {}
        if not isinstance(isos_conf, dict):
            return  # validate_direct_boot_config reports the shape
        problems = []
        for cluster_name, cluster in (self.config.get("clusters") or {}).items():
            for vm_name, vm_info in (cluster.get("vms") or {}).items():
                cdroms = vm_info.get("cdroms") or []
                if not isinstance(cdroms, list):
                    continue  # and this one
                for i, entry in enumerate(cdroms):
                    where = f"{cluster_name}.vms.{vm_name}.cdroms[{i}]"
                    if isinstance(entry, dict) and entry.get("source"):
                        continue
                    if isinstance(entry, str):
                        name = entry
                    elif isinstance(entry, dict) and entry.get("name"):
                        name = entry["name"]
                    else:
                        problems.append(
                            f"{where} is {entry!r}, which names no iso and "
                            f"gives no source")
                        continue
                    if not isinstance(name, str) or name not in isos_conf:
                        problems.append(
                            f"{where} names the iso {name!r}, which isos: "
                            f"does not declare")
                    elif not (isinstance(isos_conf[name], dict)
                              and isos_conf[name].get("uri")):
                        # what _resolve_isos() and _iso_paths_from_cache()
                        # need of it to fetch it, or find it in the cache
                        problems.append(
                            f"{where} names the iso {name!r}, whose isos: "
                            f"entry gives no uri")
        if problems:
            raise ConfigError(
                "invalid cdroms configuration: " + "; ".join(problems)
                + " (a cdrom names an isos: entry, or gives its source:)")

    def _resolve_isos(self, names: set | None = None) -> dict[str, str]:
        """Download and cache ISOs declared in the ``isos:`` config section.

        Args:
            names: restrict the work to these declarations. ``None`` means
                every one, which is what a full provision wants.

        Returns a mapping of iso_name -> local_file_path.
        """
        isos_conf = self.config.get("isos", {}) if self.config else {}
        if not isos_conf:
            return {}
        if not isinstance(isos_conf, dict):
            raise ValueError(
                "'isos:' must be a mapping of <name>: {uri: ..., checksum: ...}, "
                f"got {type(isos_conf).__name__}")

        if names is not None:
            isos_conf = {k: v for k, v in isos_conf.items() if k in names}
            if not isos_conf:
                return {}

        self._refuse_iso_boot_under_container_runtime()

        cache_conf = (self.app_config or {}).get("cache", {})
        cache = ImageCache.from_config(cache_conf)

        resolved: dict[str, str] = {}
        for name, iso_conf in isos_conf.items():
            if not isinstance(iso_conf, dict):
                raise ValueError(
                    f"iso '{name}' must be a mapping with at least a 'uri' key"
                )
            uri = iso_conf.get("uri")
            if not uri:
                raise ValueError(f"iso '{name}' missing 'uri'")
            checksum = iso_conf.get("checksum")
            filename = self._iso_cache_filename(name, uri)

            resolved[name] = self._ensure_iso_present(
                name, uri, cache.cache_path_for(uri, filename=filename),
                checksum)

        return resolved

    def _ensure_iso_present(self, name: str, uri: str, local_path: str,
                            checksum: str | None) -> str:
        """
        Make sure the ISO for *name* sits at *local_path*, and return it.

        Never writes over a file that already exists, and never deletes one.
        The downloader writes straight to its destination — ``curl -o``
        and the urllib fallback truncate it on open, and the helper removes
        the file outright when an attempt fails — so fetching over an
        existing ISO destroys media a running guest may have attached, and
        evicting a checksum mismatch does exactly the same. That held
        whether or not the cache was enabled, and scoping resolution to the
        VMs being created does not help when a new VM and a running one
        reference the *same* ISO (#164 FB-5).

        A new download goes to a private staging file beside the destination,
        is verified there, and is published with a link that fails rather
        than replaces — so a second resolver can never see a partially
        written file at the destination, and a failed download can only ever
        delete staging.
        """
        if os.path.isfile(local_path):
            if checksum and not ImageCache.verify_checksum(local_path, checksum):
                raise ProvisionError(
                    f"iso '{name}' at {local_path} does not match its "
                    f"declared checksum. Refusing to replace or remove it — a "
                    f"guest may have it attached. Move it aside yourself and "
                    f"re-run.")
            return local_path

        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        # this call's own: a run in another PID namespace sharing the cache
        # can have the same PID (#227)
        staging = f"{local_path}.part-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            if not self._download_iso(uri, staging):
                raise ProvisionError(
                    f"failed to download iso '{name}' from {uri}")
            if checksum and not ImageCache.verify_checksum(staging, checksum):
                raise ProvisionError(
                    f"iso '{name}' downloaded from {uri} does not match its "
                    f"declared checksum")
            try:
                os.link(staging, local_path)
            except FileExistsError:
                # Another run published it while this one was downloading.
                # Keep theirs: replacing it could swap media under a guest
                # that already has it attached.
                self.logger.info(
                    f"iso '{name}' was published concurrently; keeping "
                    f"{local_path}")
                # But it satisfies *their* declaration, not necessarily
                # this one — two projects can share a cache key while
                # declaring different checksums, and only this run's staging
                # file has been verified so far (#164 FB-5).
                if checksum and not ImageCache.verify_checksum(
                        local_path, checksum):
                    raise ProvisionError(
                        f"iso '{name}' at {local_path} was published by "
                        f"another run and does not match the checksum this "
                        f"project declares. Leaving it in place — a guest may "
                        f"have it attached — and refusing to use it here."
                    ) from None
            except OSError as exc:
                # No usable atomic publish. The obvious fallback — check that
                # the destination is absent, then os.replace() — is a race:
                # another run can publish and attach between the two, and
                # this one then replaces media a guest is using. Refuse
                # instead (#164 FB-5).
                raise ProvisionError(
                    f"could not publish iso '{name}' to {local_path}: {exc}. "
                    f"boxman publishes a downloaded ISO with a hard link, "
                    f"which fails rather than overwriting media a guest may "
                    f"have open; put the image cache on a filesystem that "
                    f"supports hard links."
                ) from exc
        finally:
            with contextlib.suppress(OSError):
                os.remove(staging)

        return local_path

    def _inject_resolved_iso(
        self, vm_info: dict, resolved_isos: dict[str, str]
    ) -> dict:
        """Resolve ``cdroms:`` name references and inject ``_resolved_iso_path``.

        Returns a shallow copy of vm_info with:
        - Each cdrom entry expanded to carry ``source: <local_path>``, made
          absolute with ``~`` expanded (:func:`media_path`). Entries
          may be a plain string (an iso name), a ``{name: <iso>}`` mapping, a
          ``{source: <local path>}`` mapping, or both together — in which case
          the explicit source wins and the name is only a label; anything else
          is a clear error.
        - ``_resolved_iso_path`` set to ``cdroms[0]['source']`` when
          ``boot_order[0] == 'cdrom'``
        """
        cdroms = vm_info.get("cdroms", [])
        if not cdroms:
            return {**vm_info}

        def _resolve_name(iso_name: str) -> str:
            if iso_name not in resolved_isos:
                raise ValueError(
                    f"cdroms references unknown iso '{iso_name}'. "
                    f"Declare it in the 'isos:' section."
                )
            return resolved_isos[iso_name]

        resolved_cdroms = []
        for cdrom in cdroms:
            if isinstance(cdrom, str):
                entry = {"name": cdrom, "source": _resolve_name(cdrom)}
            elif isinstance(cdrom, dict) and cdrom.get("source"):
                # An explicit source wins over a name. SKILL.md documents
                # ``{name: installer, source: /iso/ubuntu.iso}``, where the
                # name is a label rather than a lookup into ``isos:`` —
                # checking name first rejected that documented form with
                # "cdroms references unknown iso" (#164 FB-5).
                entry = dict(cdrom)
            elif isinstance(cdrom, dict) and cdrom.get("name"):
                entry = {**cdrom, "source": _resolve_name(cdrom["name"])}
            else:
                raise ValueError(
                    f"invalid cdroms entry {cdrom!r}: expected a string iso "
                    f"name, a {{name: <iso>}} mapping, or a {{source: <path>}} "
                    f"mapping"
                )
            # Absolute, with `~` expanded, as cdrom.py and `workspace.path`
            # read theirs, so that every reader of the entry --
            # virt-install's `--cdrom` and `--disk`, the configure step's
            # attach, update's comparison, the eject of install-only media
            # -- is handed the one path. Passed on as written, a
            # `~/isos/x.iso` boot ISO reached `--cdrom` unexpanded, and
            # virt-install looked for it under the current directory (#294).
            # A relative source is still taken from the current directory.
            entry["source"] = media_path(str(entry["source"]))
            resolved_cdroms.append(entry)

        result = {**vm_info, "cdroms": resolved_cdroms}

        boot_order = vm_info.get("boot_order", ["hd"])
        if boot_order and boot_order[0] == "cdrom" and resolved_cdroms:
            first_source = resolved_cdroms[0].get("source")
            if first_source:
                result["_resolved_iso_path"] = first_source

        return result

    def _resolved_network_specs(self, cluster_name: str, vm_info: dict) -> list[dict]:
        """Namespaced ``{name, mac}`` specs for a direct-boot VM's ``networks:``.

        Direct-boot VMs (ISO/PXE) attach networks at ``virt-install`` time, so
        the raw cluster-network name must be namespaced exactly as cluster
        networks are defined (``bprj__…__clstr__…__<name>``). An entry is a
        bare name or a ``{name, mac}`` mapping; an optional ``mac`` pins the
        NIC's address (lower-cased, so it compares equal to a ``dhcp.hosts``
        reservation), ``None`` lets libvirt generate one.
        """
        specs = []
        for net in vm_info.get("networks") or []:
            if isinstance(net, str) and net:
                name, mac = net, None
            elif isinstance(net, dict) and net.get("name"):
                name, mac = net["name"], net.get("mac")
            else:
                continue
            specs.append({
                "name": self.full_network_name(
                    project_config=self.config,
                    cluster_name=cluster_name,
                    network_name=name,
                ),
                # canonical, not merely lowercased: the spec is what reaches
                # virt-install, and it has to compare equal to a dhcp.hosts
                # reservation spelled the other way (#171 A1)
                "mac": canonical_mac(mac) if mac else None,
            })
        return specs

    def _resolve_iso_config(self, full_vm_names: set | None = None) -> None:
        """Resolve ISO/cdrom/network references for direct-boot VMs, in place.

        Downloads+caches declared ``isos:``, expands each VM's ``cdroms:`` to
        local sources, sets ``_resolved_iso_path`` for cdrom-boot VMs, and
        namespaces ``networks:`` into ``_resolved_networks`` (``{name, mac}``
        specs, see :meth:`_resolved_network_specs`). Mutating
        ``self.config`` means both the clone subprocesses and the later
        configure/start step observe the resolved values (otherwise the resolved
        ISO source never reaches the CDROM-attach path). Idempotent.

        This is the *fetching* half of media resolution, and it belongs to the
        paths that create VMs. :meth:`_normalize_cdroms_for_update` is the
        pure half.

        Args:
            full_vm_names: restrict the work to these VMs and the media they
                reference. Resolving every declared ISO for every VM meant an
                update adding one new VM would also fetch media used only by
                guests already running — and with caching disabled the
                downloader writes straight to the cache path, truncating an
                ISO an existing guest has open (#164 FB-5).
        """
        clusters = self.config.get("clusters", {})
        if not clusters:
            return

        prj_name = f'bprj__{self.config["project"]}__bprj'
        targets = []
        for cluster_name, cluster in clusters.items():
            for vm_name, vm_info in cluster.get("vms", {}).items():
                full = f"{prj_name}_{cluster_name}_{vm_name}"
                if full_vm_names is not None and full not in full_vm_names:
                    continue
                targets.append((cluster_name, cluster, vm_name, vm_info))

        if not targets:
            return

        needed: set = set()
        for _cluster_name, _cluster, _vm_name, vm_info in targets:
            needed |= self._cdrom_iso_names(vm_info)

        # The helpers report a malformed isos:/cdroms:/networks: entry as a
        # bare ValueError. Nothing between here and main() catches one, so it
        # surfaced as a traceback and exit 1 instead of a one-line error.
        try:
            resolved_isos = self._resolve_isos(needed)
            for cluster_name, cluster, vm_name, vm_info in targets:
                resolved = self._inject_resolved_iso(vm_info, resolved_isos)
                if self._is_diskless_boot(resolved):
                    # Specs, not names. The {name, mac} form is what carries a
                    # pinned MAC through to virt-install -- taking only the
                    # names here would drop every pin without failing anywhere
                    # until a DHCP reservation quietly stopped matching its NIC.
                    resolved["_resolved_networks"] = self._resolved_network_specs(
                        cluster_name, resolved)
                cluster["vms"][vm_name] = resolved
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    def ensure_templates_exist(self) -> bool:
        """
        Check if any cluster's base_image refers to a template defined in the
        ``templates`` section of the config. If the template VM does not exist,
        create it automatically.

        Only the clusters whose provider builds images (the ``images``
        capability) are asked: a template is a VM of that provider, built
        and kept by it. A docker-compose cluster's containers are made from
        Docker images, and a cluster a sub-command leaves out
        (:attr:`_vm_clusters`) is not cloned from anything.

        Returns:
            True if all required templates exist (or were created), False on failure.
        """
        templates = self.config.get('templates', {})
        if not templates:
            return True  # nothing to do

        # build a mapping: template VM name -> template key
        tpl_name_to_key: dict[str, str] = {}
        for tpl_key, tpl_conf in templates.items():
            vm_name = tpl_conf.get('name', tpl_key)
            tpl_name_to_key[vm_name] = tpl_key
            # also map by the key itself in case base_image uses the key
            tpl_name_to_key[tpl_key] = tpl_key

        # collect which templates are referenced by clusters or individual
        # VMs, and the first cluster that clones from each
        needed_template_keys: set = set()
        template_users: dict[str, str] = {}
        for cluster_name, cluster in self._vm_clusters.items():
            if not self.cluster_can(cluster_name, 'images'):
                continue
            base_image = cluster.get('base_image', '')
            if base_image in tpl_name_to_key:
                needed_template_keys.add(tpl_name_to_key[base_image])
                template_users.setdefault(
                    tpl_name_to_key[base_image], cluster_name)
            for _vm_name, vm_info in cluster.get('vms', {}).items():
                vm_base = vm_info.get('base_image', '')
                if vm_base and vm_base in tpl_name_to_key:
                    needed_template_keys.add(tpl_name_to_key[vm_base])
                    template_users.setdefault(
                        tpl_name_to_key[vm_base], cluster_name)

        if not needed_template_keys:
            return True  # no cluster uses a template as base_image

        # check which of the needed templates already exist as VMs
        missing_keys: list = []      # template VM not registered at all
        broken_keys: list = []       # registered, but backing disk gone
        for tpl_key in needed_template_keys:
            tpl_conf = templates[tpl_key]
            tpl_vm_name = tpl_conf.get('name', tpl_key)

            # ask the provider if the VM exists: the session of a cluster
            # that clones from it, whose provider the template is a VM of.
            # Not the default session: on a project that names
            # docker-compose first under provider:, that one could answer
            # neither question, and a template whose disk is gone was taken
            # for a sound one.
            # A provider with images answers both questions asked here.
            session = self.session_for_cluster(template_users[tpl_key])
            exists = session.vm_exists(tpl_vm_name)

            if exists:
                # The domain is registered, but its backing qcow2 file may
                # have been deleted out from under libvirt. virt-clone then
                # fails inscrutably during provision; detect it up-front and
                # rebuild via the existing force-recreate path which already
                # does destroy + undefine --remove-all-storage on its own.
                disks_ok = True
                try:
                    disks_ok = session.template_disks_present(tpl_vm_name)
                except Exception as exc:
                    self.logger.warning(
                        f"could not verify template '{tpl_vm_name}' disks: {exc}")
                if not disks_ok:
                    self.logger.warning(
                        f"template VM '{tpl_vm_name}' is registered with libvirt "
                        f"but its disk file is missing on the host — rebuilding "
                        f"the template (force=True will destroy the orphan domain)")
                    broken_keys.append(tpl_key)
                else:
                    self.logger.info(
                        f"template VM '{tpl_vm_name}' already exists, skipping creation")
            else:
                self.logger.info(
                    f"template VM '{tpl_vm_name}' (key='{tpl_key}') does not exist, "
                    f"will create it before provisioning")
                missing_keys.append(tpl_key)

        if not missing_keys and not broken_keys:
            return True

        failed: list[str] = []
        if missing_keys:
            self.logger.info(
                f"auto-creating {len(missing_keys)} missing template(s): {missing_keys}")
            failed += self._create_templates_impl(
                requested=missing_keys, force=False)
        if broken_keys:
            self.logger.info(
                f"auto-rebuilding {len(broken_keys)} broken template(s): {broken_keys}")
            failed += self._create_templates_impl(
                requested=broken_keys, force=True)

        if failed:
            # returning True here would let provisioning carry on and clone
            # from a template whose cloud-init never finished
            self.logger.error(
                f"template(s) {', '.join(failed)} could not be built, so the "
                f"VMs that use them cannot be cloned")
            return False

        return True
