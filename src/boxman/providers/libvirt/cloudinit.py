"""
Cloud-init support for libvirt provider.

Creates template VMs from cloud images by:
1. Building a NoCloud seed ISO (user-data + meta-data)
2. Copying the base cloud image
3. Running virt-install --import with both disks

Preset user-data / meta-data / network-config strings and the
``hash_password`` helper were moved to
:mod:`boxman.images.cloudinit_presets` in Phase 2.7 to shrink
this module. They remain importable from here for backwards
compatibility.
"""

import base64
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
from typing import Any

import invoke

from boxman import log
from boxman.exceptions import ProvisionError, TemplateError
from boxman.image_cache import ImageCache
from boxman.images.cloudinit_presets import (  # noqa: F401 — re-exported for back-compat
    DEFAULT_DONE_MARKER,
    DEFAULT_META_DATA,
    DEFAULT_NETWORK_CONFIG,
    DEFAULT_USER_DATA,
)
from boxman.images.cloudinit_presets import (
    hash_password as _hash_password,
)
from boxman.images.iso_image import build_iso
from boxman.loggers.logger import is_verbose
from boxman.utils.http_download import download_url
from boxman.utils.jinja_env import substitute_env
from boxman.utils.shell import run as _shell_run

from .commands import VirshCommand, VirtInstallCommand, virt_install_path
from .destroy_vm import shutdown_and_wait as _shutdown_and_wait
from .destroy_vm import wait_until_shut_off as _wait_until_shut_off
from .virsh_parse import parse_domblklist

#: A guest-exec that does nothing: it succeeds once the guest agent allows
#: guest-exec, which Rocky/RHEL agents refuse until cloud-init restarts them.
GUEST_EXEC_PROBE = (
    '{"execute":"guest-exec","arguments":'
    '{"path":"/bin/sh","arg":["-c","echo ok"],'
    '"capture-output":true}}'
)


class CloudInitTemplate:
    """
    Create a libvirt VM template from a cloud image + cloud-init config.
    """

    def __init__(
        self,
        template_name: str,
        image_path: str,
        cloudinit_userdata: str | None = None,
        cloudinit_metadata: str | None = None,
        cloudinit_network_config: str | None = None,
        cloudinit_done_marker: str | None = None,
        cloudinit_agent_timeout: int = 300,
        cloudinit_guest_exec_timeout: int = 120,
        cloudinit_done_timeout: int = 120,
        cloudinit_fallback_timeout: int = 180,
        workdir: str | None = None,
        provider_config: dict[str, Any] | None = None,
        memory: int = 2048,
        vcpus: int = 2,
        os_variant: str = "generic",
        disk_format: str = "qcow2",
        disk_size: str | None = None,
        network: str = "default",
        bridge: str | None = None,
        image_checksum: str | None = None,
        image_cache: ImageCache | None = None,
    ):
        self.template_name = template_name
        self.image_path = self._resolve_image_path(image_path)
        self.cloudinit_userdata = cloudinit_userdata
        self.cloudinit_metadata = cloudinit_metadata
        self.cloudinit_network_config = cloudinit_network_config
        # when the stock user-data is used, boxman knows what marks the end of
        # it: DEFAULT_USER_DATA writes this file. That makes the completion of
        # an implicit template -- one synthesised from `base_image: oci://…`,
        # which has nowhere to declare a marker -- verifiable like any other
        if cloudinit_done_marker is None and cloudinit_userdata is None:
            cloudinit_done_marker = DEFAULT_DONE_MARKER

        self.cloudinit_done_marker = cloudinit_done_marker

        # Timeouts for the cloud-init verification phase, all in seconds and
        # all overridable per template from conf.yml. Templates that install a
        # lot of packages routinely blow past the defaults.
        #: wait for the qemu guest agent to answer guest-ping
        self.cloudinit_agent_timeout = self._timeout(
            cloudinit_agent_timeout, 'cloudinit_agent_timeout')
        #: wait for guest-exec to stop being blacklisted by the agent
        self.cloudinit_guest_exec_timeout = self._timeout(
            cloudinit_guest_exec_timeout, 'cloudinit_guest_exec_timeout')
        #: wait for ``cloudinit_done_marker`` to appear in the guest
        self.cloudinit_done_timeout = self._timeout(
            cloudinit_done_timeout, 'cloudinit_done_timeout')
        #: blind wait used when the guest cannot be polled at all
        self.cloudinit_fallback_timeout = self._timeout(
            cloudinit_fallback_timeout, 'cloudinit_fallback_timeout')

        self.workdir = os.path.expanduser(workdir) if workdir else tempfile.mkdtemp(prefix="boxman-cloudinit-")
        self.provider_config = provider_config or {}
        self.memory = memory
        self.vcpus = vcpus
        self.os_variant = os_variant
        self.disk_format = disk_format
        self.disk_size = disk_size
        self.network = network
        self.bridge = bridge
        self.image_checksum = image_checksum
        self.image_cache = image_cache
        self.logger = log

        self.logger.debug(f"CloudInitTemplate provider_config: {provider_config}")

        self.virsh = VirshCommand(provider_config=provider_config)
        self.virt_install = VirtInstallCommand(provider_config=provider_config)
        self.logger.info(f"using virt-install command: {self.virt_install.command_path}")
        self.logger.info(f"using virsh command: {self.virsh.command_path}")

    @staticmethod
    def _timeout(value: Any, key: str) -> int:
        """
        Coerce a configured timeout to a whole number of seconds.

        yaml hands back whatever was written: `"300"` if it was quoted, a float
        if it had a decimal point, None for a key left empty. All three reach
        the ``//`` in the wait loops and raise TypeError there -- long after
        virt-install has booted the VM. Fail here instead, with the key name.

        Raises:
            ValueError: on anything that is not a positive whole number
        """
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            raise ValueError(
                f"{key} must be a whole number of seconds, got {value!r}") from None

        if seconds < 0:
            raise ValueError(
                f"{key} must not be negative, got {seconds}")

        return seconds

    @staticmethod
    def _resolve_image_path(image_path: str) -> str:
        if image_path.startswith("file://"):
            image_path = image_path[len("file://"):]
        if image_path.startswith(("http://", "https://", "oci://")):
            return image_path
        return os.path.expanduser(image_path)

    @staticmethod
    def _oci_cache_url(image_ref: str) -> str:
        """Build a collision-free cache URL for an OCI ref.

        ``ImageCache`` keys by the URL basename, so two ``oci://`` refs that
        share a final ``repo:tag`` but differ in registry host or repo path
        (e.g. ``regA/team1/ubuntu:latest`` vs ``regB/team2/ubuntu:latest``)
        would collide on one cache file — and the OCI path carries no checksum
        to catch it. Encode a hash of the FULL ref into the basename so distinct
        images map to distinct cache files.
        """
        ref = image_ref[len("oci://"):] if image_ref.startswith("oci://") else image_ref
        digest = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:16]
        tail = ref.rsplit("/", 1)[-1]
        safe = "".join(c if (c.isalnum() or c in "._-") else "-" for c in tail)
        return f"oci-cache:///{safe}-{digest}.qcow2"

    def _check_vm_exists(self) -> bool:
        return self._domain_present() is True

    def _domain_present(self) -> bool | None:
        """Whether the template's domain is defined, or ``None`` when libvirt
        could not be asked."""
        result = self.virsh.execute("list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            return None
        names = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
        return self.template_name in names

    def build_seed_iso(self, nocloud_dir: str, seed_iso_path: str) -> bool:
        self.logger.info(f"building cloud-init seed ISO: {seed_iso_path}")

        network_config_path = os.path.join(nocloud_dir, "network-config")
        network_flag = ""
        if os.path.exists(network_config_path):
            network_flag = f" --network-config={shlex.quote(network_config_path)}"

        result = self.virsh.execute_shell(
            f"cloud-localds{network_flag} {shlex.quote(seed_iso_path)} "
            f"{shlex.quote(os.path.join(nocloud_dir, 'user-data'))} "
            f"{shlex.quote(os.path.join(nocloud_dir, 'meta-data'))}",
            hide=not is_verbose(logging.DEBUG), warn=True,
        )
        if result.ok:
            self.logger.info("seed ISO created with cloud-localds")
            return True

        # Fallback: include network-config in the ISO if present
        files = [os.path.join(nocloud_dir, 'user-data'),
                 os.path.join(nocloud_dir, 'meta-data')]
        if os.path.exists(network_config_path):
            files.append(network_config_path)

        tool = build_iso(self.virsh.execute_shell, seed_iso_path, "cidata",
                         files)
        if tool:
            self.logger.info(f"seed ISO created with {tool}")
            return True

        self.logger.error(
            "failed to create seed ISO. Install one of: "
            "cloud-image-utils, genisoimage, mkisofs, or xorrisofs"
        )
        return False

    def _resolve_bridge(self) -> str | None:
        """
        Resolve the bridge device name to use for the VM network.

        Priority:
          1. Explicit ``bridge`` parameter (e.g. 'virbr0')
          2. Look up the bridge device from the libvirt network name

        Returns:
            The bridge device name (e.g. 'virbr0') or None if unresolvable.
        """
        if self.bridge:
            self.logger.info(f"using explicit bridge device: {self.bridge}")
            return self.bridge

        # Try to discover the bridge from the libvirt network
        net_name = self.network
        self.logger.info(
            f"resolving bridge device from libvirt network '{net_name}'...")

        # Ensure the network is active first
        self._ensure_network_active()

        # Use virsh net-info to get the bridge name
        result = self.virsh.execute(
            "net-info", net_name, hide=True, warn=True)
        if result.ok:
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.lower().startswith("bridge:"):
                    bridge_name = line.split(":", 1)[1].strip()
                    if bridge_name:
                        self.logger.info(
                            f"resolved bridge '{bridge_name}' from "
                            f"network '{net_name}'")
                        return bridge_name

        self.logger.warning(
            f"could not resolve bridge from network '{net_name}', "
            f"falling back to network-based connection")
        return None

    def _ensure_network_active(self) -> bool:
        """
        Ensure the libvirt network used by this template is active.

        Returns:
            True if the network is active, False otherwise.
        """
        net_name = self.network
        self.logger.info(f"checking if libvirt network '{net_name}' is active...")

        result = self.virsh.execute(
            "net-list", "--all", "--name", hide=True, warn=True)
        if not result.ok:
            self.logger.warning("could not list libvirt networks")
            return False

        existing = [n.strip() for n in result.stdout.strip().split("\n")
                    if n.strip()]
        if net_name not in existing:
            self.logger.error(
                f"libvirt network '{net_name}' does not exist. "
                f"Create it first or specify a bridge device directly.")
            return False

        # Check if active
        result = self.virsh.execute(
            "net-list", "--name", hide=True, warn=True)
        if result.ok:
            active = [n.strip() for n in result.stdout.strip().split("\n")
                      if n.strip()]
            if net_name in active:
                self.logger.info(f"libvirt network '{net_name}' is active")
                return True

        # Start it
        self.logger.info(
            f"libvirt network '{net_name}' is inactive, starting...")
        result = self.virsh.execute("net-start", net_name, warn=True)
        if result.ok:
            self.logger.info(f"libvirt network '{net_name}' started")
            return True

        self.logger.error(
            f"failed to start network '{net_name}': {result.stderr}")
        return False

    @staticmethod
    def _write_fresh(path: str, text: str) -> None:
        """
        Write *text* to a new file at *path*, replacing whatever was there.

        An earlier build that ran as another user (root, or the docker
        runtime) leaves seed files this user cannot open for writing, though
        the directory lets them be replaced (#238). So the old entry is
        unlinked and the new file created exclusively: nothing found at the
        path, or put there in between -- a file, a symlink -- is written
        through. The user-data carries password hashes.
        """
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        with open(path, "x") as fobj:
            fobj.write(text)

    def prepare_nocloud_dir(self, base_dir: str) -> str:
        nocloud_dir = os.path.join(base_dir, "nocloud")
        os.makedirs(nocloud_dir, exist_ok=True)

        userdata = self.cloudinit_userdata
        if not userdata:
            userdata = DEFAULT_USER_DATA.format(hostname=self.template_name)

        # Replace ${env:VAR} placeholders with actual environment variables
        # (run first so ${hash:${env:VAR}} resolves the env var before hashing)
        userdata = substitute_env(userdata)

        # Replace ${hash:plaintext} placeholders with SHA-512 hashed passwords
        def _hash_repl(m):
            hashed = self.hash_password(m.group(1))
            self.logger.info("hashed password for cloud-init user (placeholder replaced)")
            # Wrap in single quotes so YAML doesn't interpret $ in the hash
            return f"'{hashed}'"

        userdata = re.sub(
            r'\$\{hash:([^}]+)\}',
            _hash_repl,
            userdata
        )

        userdata_path = os.path.join(nocloud_dir, "user-data")
        self._write_fresh(userdata_path, userdata)
        self.logger.info(f"wrote user-data to {userdata_path}")
        self.logger.debug(f"user-data content:\n{userdata}")

        metadata = self.cloudinit_metadata
        if not metadata:
            metadata = DEFAULT_META_DATA.format(
                instance_id=f"{self.template_name}-001",
                hostname=self.template_name,
            )
        metadata_path = os.path.join(nocloud_dir, "meta-data")
        self._write_fresh(metadata_path, metadata)
        self.logger.info(f"wrote meta-data to {metadata_path}")

        # Use custom network config if provided, otherwise use default DHCP config.
        # Set cloudinit_network_config to "disabled" to skip the network-config
        # file entirely (useful for distros like Rocky/CentOS where the default
        # netplan v2 config can conflict with NetworkManager).
        network_config = self.cloudinit_network_config
        if network_config and network_config.strip().lower() == "disabled":
            self.logger.info("network-config disabled by user — skipping")
            # Remove any stale network-config from a previous run so
            # build_seed_iso does not accidentally include it.
            stale = os.path.join(nocloud_dir, "network-config")
            if os.path.exists(stale):
                os.remove(stale)
                self.logger.info(f"removed stale network-config: {stale}")
        else:
            if not network_config:
                network_config = DEFAULT_NETWORK_CONFIG
            network_config_path = os.path.join(nocloud_dir, "network-config")
            self._write_fresh(network_config_path, network_config)
            self.logger.info(f"wrote network-config to {network_config_path}")

        return nocloud_dir

    def copy_base_image(self, dst_path: str) -> bool:
        if self.image_path.startswith(("http://", "https://")):
            return self._fetch_remote_image(self.image_path, dst_path)

        if self.image_path.startswith("oci://"):
            # Pull the qcow2 from an OCI registry via oras, reusing the same
            # cache + sparse-copy machinery as the http(s) path. The cache is
            # keyed by a collision-free URL derived from the FULL ref (registry
            # host + repo path + tag), not just the mutable repo:tag basename.
            ref = self.image_path
            return self._fetch_remote_image(
                self._oci_cache_url(ref), dst_path,
                download_fn=lambda _url, dst: self._download_oci_image(ref, dst))

        # Local file copy
        if not self.image_path:
            self.logger.error(
                "base cloud image path is empty. "
                "Check that 'image:' (not 'file:') is set in the template config.")
            return False

        if not os.path.exists(self.image_path):
            self.logger.error(
                f"base cloud image not found: '{self.image_path}' "
                f"(resolved from template config 'image' field)")
            return False

        return self._copy_local(self.image_path, dst_path)

    def _fetch_remote_image(self, url: str, dst_path: str, download_fn=None) -> bool:
        """
        Obtain a remote image and place it at *dst_path*.

        Flow
        ----
        1. If caching is enabled and the image is already cached, use it.
        2. Otherwise download (to the cache dir when caching is enabled,
           directly to *dst_path* when it is not).
        3. Verify the checksum if one was specified; abort on mismatch.
        4. Copy from cache to *dst_path* (no-op when cache is disabled and
           the download went directly to *dst_path*), and verify the copy
           as well.

        *download_fn* selects how the image is obtained on a cache miss; it
        defaults to the http(s) downloader. The OCI path passes
        :meth:`_download_oci_image` instead.
        """
        download_fn = download_fn or self._download_image
        cache = self.image_cache

        if cache and cache.enabled:
            # Obtain (or reuse) the cached copy.
            src = cache.ensure(url, download_fn)
            if src is None:
                return False

            # Verify checksum against the cached file.
            if self.image_checksum:
                if not self._verify_checksum(src):
                    return False

            # Copy sparse from cache to the template workdir.
            if not self._copy_local(src, dst_path):
                return False
            # ...and verify the copy too, which is what the template is built
            # from: another run can put a download of its own at the cache
            # path between the check above and the copy (#227)
            if self.image_checksum and not self._verify_checksum(dst_path):
                if os.path.exists(dst_path):
                    os.remove(dst_path)
                return False
            return True

        else:
            # No cache — download directly to dst_path.
            if not download_fn(url, dst_path):
                return False

            if self.image_checksum:
                if not self._verify_checksum(dst_path):
                    if os.path.exists(dst_path):
                        os.remove(dst_path)
                    return False

            return True

    def _verify_checksum(self, file_path: str) -> bool:
        """Verify self.image_checksum against file_path; log and return bool."""
        try:
            ok = ImageCache.verify_checksum(file_path, self.image_checksum)
        except ValueError as exc:
            self.logger.error(str(exc))
            return False
        if not ok:
            self.logger.error(
                f"checksum verification failed for '{file_path}' — aborting")
        return ok

    def _copy_local(self, src: str, dst: str) -> bool:
        """Sparse-copy a local file; falls back to shutil.copy2."""
        self.logger.info(f"copying image {src} -> {dst}")
        result = self.virsh.execute_shell(
            f'rsync --sparse --progress {shlex.quote(src)} {shlex.quote(dst)}',
            hide=not is_verbose(logging.DEBUG), warn=True,
        )
        if result.ok:
            self.logger.info("image copied (sparse via rsync)")
            return True
        try:
            shutil.copy2(src, dst)
            self.logger.info("image copied via shutil.copy2")
            return True
        except Exception as exc:
            self.logger.error(f"failed to copy image: {exc}")
            return False

    def _resize_disk_image(self, image_path: str, size: str) -> bool:
        """
        Resize a qcow2 disk image to the given size using qemu-img.

        Args:
            image_path: Path to the disk image.
            size: Target size (e.g. '20G', '50G'). If the value is smaller
                  than the current image size, this is a no-op (shrinking
                  is not supported by qemu-img resize without --shrink).

        Returns:
            True if successful, False otherwise.
        """
        self.logger.info(f"resizing disk image {image_path} to {size}")
        result = self.virsh.execute_shell(
            f'qemu-img resize "{image_path}" {size}',
            hide=not is_verbose(logging.DEBUG), warn=True,
        )
        if result.ok:
            self.logger.info(f"disk image resized to {size}")
            return True

        self.logger.error(f"failed to resize disk image: {result.stderr}")
        return False

    def _download_image(self, url: str, dst_path: str) -> bool:
        """Download a cloud image from a URL: :func:`download_url`.

        The template kept a copy of that downloader, and #216 and #224 each
        had to be fixed in both (#227).
        """
        return download_url(url, dst_path)

    def _download_oci_image(self, image_ref: str, dst_path: str) -> bool:
        """Pull a qcow2 from an OCI registry (via oras) to *dst_path*.

        Used as the ``download_fn`` of :meth:`_fetch_remote_image` for oci://
        sources (mirrors the :meth:`_download_image` contract: write *dst_path*,
        return a bool). oras pulls into a temp dir on the SAME filesystem as
        *dst_path*, then the qcow2 is atomically renamed into place — so an
        interrupted multi-GB pull can never leave a truncated file that a later
        run would treat as a valid (checksum-less) cache hit.
        """
        from boxman.images.oci_pull import pull_oci_image

        self.logger.info(
            f"pulling base image from OCI registry {image_ref} -> {dst_path}")
        # beside *dst_path* as given: abspath folds ``link/..`` as text into
        # what can be another directory, and so does the name mkdtemp
        # returns since Python 3.12, so only its last component is kept
        # (#260)
        dst_dir = os.path.dirname(dst_path) or os.curdir
        os.makedirs(dst_dir, exist_ok=True)
        tmp_dir = os.path.join(dst_dir, os.path.basename(
            tempfile.mkdtemp(prefix=".boxman-oci-pull-", dir=dst_dir)))
        try:
            qcow2 = pull_oci_image(image_ref, tmp_dir)
            os.replace(qcow2, dst_path)  # atomic rename on the same filesystem
            self.logger.info("OCI image pull complete")
            return True
        except (RuntimeError, ValueError, OSError) as exc:
            self.logger.error(f"failed to pull OCI image '{image_ref}': {exc}")
            if os.path.exists(dst_path):
                os.remove(dst_path)
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _agent_command(self, payload: str) -> invoke.runners.Result:
        """
        Run a QEMU guest-agent command against the template VM.

        Routes through :class:`VirshCommand` instead of a raw ``virsh …``
        shell string so the configured libvirt ``uri``, a ``virsh_cmd``
        override, sudo, and runtime wrapping all apply — a raw string would
        silently hit the default local libvirt daemon.
        """
        # the payload is passed raw: VirshCommand.build_command quotes
        # every value centrally (shlex.quote), so a pre-quoted payload
        # would end up double-quoted
        return self.virsh.execute(
            "qemu-agent-command", self.template_name, payload,
            hide=True, warn=True)

    def _wait_cloudinit_fallback(self, seconds: int | None = None) -> None:
        """
        Time-based fallback: wait *seconds* for cloud-init to finish when
        we cannot poll via ``guest-exec`` (e.g. Rocky/RHEL where the
        guest agent blacklists ``guest-exec``).

        *seconds* defaults to ``cloudinit_fallback_timeout``.

        While waiting, periodically ping the guest agent to confirm the VM
        is still alive.
        """
        if seconds is None:
            seconds = self.cloudinit_fallback_timeout
        self.logger.info(
            f"waiting {seconds}s for cloud-init to finish "
            f"(guest-exec unavailable, using time-based fallback)...")
        for i in range(0, seconds, 10):
            time.sleep(10)
            # Confirm the VM is still responsive
            ping = self._agent_command('{"execute":"guest-ping"}')
            if not ping.ok:
                self.logger.warning(
                    f"guest agent stopped responding after {i + 10}s — "
                    f"VM may have crashed")
                break
            elapsed = i + 10
            if elapsed % 30 == 0:
                self.logger.info(
                    f"still waiting for cloud-init... ({elapsed}s / {seconds}s)")
        self.logger.info("fallback wait complete")

    def _poll_done_marker(self, marker_path: str, max_wait: int | None = None) -> bool:
        """
        Poll for *marker_path* inside the guest via ``guest-exec`` with
        exponential back-off.

        *max_wait* defaults to ``cloudinit_done_timeout``.

        Returns True if the marker was found, False on timeout.
        """
        if max_wait is None:
            max_wait = self.cloudinit_done_timeout

        self.logger.info(
            f"polling for done marker: {marker_path} "
            f"(exponential back-off, max {max_wait}s)...")

        delay = 1          # initial delay in seconds
        elapsed = 0

        while elapsed < max_wait:
            check_cmd = (
                '{"execute":"guest-exec","arguments":'
                '{"path":"/bin/sh","arg":["-c",'
                '"test -f ' + marker_path + ' && echo MARKER_FOUND || echo MARKER_MISSING"],'
                '"capture-output":true}}'
            )
            res = self._agent_command(check_cmd)

            if res.ok:
                found = self._guest_exec_output(res.stdout)
                if found is not None and "MARKER_FOUND" in found:
                    self.logger.info(
                        f"done marker found: {marker_path} "
                        f"(after ~{elapsed}s)")
                    return True

            time.sleep(delay)
            elapsed += delay
            delay = min(delay * 2, 16)  # cap at 16s
            if elapsed % 15 < delay:
                self.logger.info(
                    f"still waiting for {marker_path}... "
                    f"(~{elapsed}s / {max_wait}s)")

        self.logger.error(
            f"done marker {marker_path} not found after {max_wait}s")
        return False

    def _guest_exec_output(self, guest_exec_stdout: str) -> str | None:
        """
        Run guest-exec-status for a just-started guest-exec and return the
        decoded stdout, or None on failure.
        """
        try:
            pid = json.loads(guest_exec_stdout.strip()).get(
                "return", {}).get("pid")
            if not pid:
                return None
            status_cmd = (
                f'{{"execute":"guest-exec-status",'
                f'"arguments":{{"pid":{pid}}}}}'
            )
            for _ in range(10):
                status_res = self._agent_command(status_cmd)
                if not status_res.ok:
                    return None
                ret = json.loads(
                    status_res.stdout.strip()).get("return", {})
                if ret.get("exited"):
                    out_data = ret.get("out-data", "")
                    if out_data:
                        return base64.b64decode(out_data).decode(
                            'utf-8', errors='replace').strip()
                    return ""
                time.sleep(1)
        except Exception:
            pass
        return None

    def _fetch_cloudinit_log(self) -> None:
        """Fetch and display the cloud-init output log via guest-exec."""
        log_script = 'cat /var/log/cloud-init-output.log 2>/dev/null'
        exec_cmd = (
            '{"execute":"guest-exec","arguments":'
            '{"path":"/bin/sh","arg":["-c","'
            + log_script
            + '"],"capture-output":true}}'
        )
        res = self._agent_command(exec_cmd)
        if not res.ok:
            return
        output = self._guest_exec_output(res.stdout)
        if output:
            self.logger.debug("cloud-init output log:")
            for line in output.splitlines():
                self.logger.debug(f"  {line}")

    def _marker_window(self) -> int:
        """
        How long to poll for the done marker where a template without one
        waits blind: ``cloudinit_done_timeout``, and never less than the
        ``cloudinit_fallback_timeout`` that the blind wait gave cloud-init.
        """
        return max(self.cloudinit_done_timeout,
                   self.cloudinit_fallback_timeout)

    def _why_marker_unseen(self) -> str:
        """What kept the done marker from being seen, as the guest is now."""
        if not self._agent_command('{"execute":"guest-ping"}').ok:
            return "the guest agent did not answer"
        if not self._agent_command(GUEST_EXEC_PROBE).ok:
            return ("the guest agent still refused guest-exec, which the "
                    "template's cloud-init has to allow before the marker "
                    "can be read")
        return "guest-exec worked, and the file was not there"

    def _await_done_marker(self, window: int, started: float) -> None:
        """
        Poll for ``cloudinit_done_marker`` for *window* seconds.

        Args:
            window: How long to poll, in seconds.
            started: ``time.monotonic()`` when the verification began.

        Raises:
            TemplateError: the marker was not seen in *window*. The VM has
                been shut down.
        """
        found = self._poll_done_marker(self.cloudinit_done_marker,
                                       max_wait=window)
        # fetched either way: on failure this is the log that says *why*,
        # and it can be read only while the VM is up
        self._fetch_cloudinit_log()
        if found:
            return

        why = self._why_marker_unseen()
        self._shutdown_template()
        waited = int(time.monotonic() - started)
        raise TemplateError(
            f"the cloud-init done marker {self.cloudinit_done_marker} was not "
            f"seen in {waited}s: {why}; raise cloudinit_done_timeout (now "
            f"{self.cloudinit_done_timeout}s) if this template's cloud-init "
            f"needs longer")

    def verify_and_shutdown(self) -> bool:
        """
        Wait for the template's cloud-init to finish, then shut the VM down.

        The wait has three steps: the guest agent answering a ping
        (``cloudinit_agent_timeout``), its ``guest-exec`` becoming usable
        (``cloudinit_guest_exec_timeout``), and the done marker appearing in
        the guest (``cloudinit_done_timeout``).

        With a ``cloudinit_done_marker``, the template is accepted only once
        the marker has been seen. Where a template without one waits blind
        for ``cloudinit_fallback_timeout`` because the guest cannot be looked
        in -- the agent has not answered, or still refuses ``guest-exec``, as
        Rocky/RHEL agents do until the box's cloud-init restarts them -- a
        template with one keeps polling for the marker instead, for
        :meth:`_marker_window`. A blind wait used to end in "created
        successfully" whatever state cloud-init was in: shut down in the
        middle of a ``dnf update``, the template had none of its runcmd done.

        Returns:
            True once the marker was seen, or, without a marker, once the
            blind wait is over. The VM is shut off.

        Raises:
            TemplateError: a done marker is configured and was not seen in
                time. The VM has been shut down, and the message says what
                was waited for, for how long, and which timeout to raise.
        """
        started = time.monotonic()
        marker = self.cloudinit_done_marker
        self.logger.info("verifying VM health: waiting for QEMU guest agent (this may take a few minutes while cloud-init installs it)...")
        agent_up = False

        # Wait up to cloudinit_agent_timeout seconds for the guest agent
        agent_poll_interval = 2
        agent_attempts = max(1, self.cloudinit_agent_timeout // agent_poll_interval)
        for i in range(agent_attempts):
            result = self._agent_command('{"execute":"guest-ping"}')
            if result.ok:
                agent_up = True
                break

            if i > 0 and i % 15 == 0:
                self.logger.debug(
                    f"still waiting for QEMU guest agent... "
                    f"({i * agent_poll_interval}s / {self.cloudinit_agent_timeout}s)")

            time.sleep(agent_poll_interval)

        if not agent_up:
            self.logger.warning("QEMU guest agent did not respond in time. OS might not be healthy or agent is not installed.")
            if marker:
                # the agent can still come: a box that installs it from its
                # cloud-init package list starts it late
                self._await_done_marker(self._marker_window(), started)
            else:
                # Even without the agent we should give cloud-init a chance
                self._wait_cloudinit_fallback()
        else:
            self.logger.info("QEMU guest agent is responding. OS is healthy.")

            # Wait for guest-exec to become available.  On distros like
            # Rocky/RHEL the agent starts with BLOCK_RPCS that forbid
            # guest-exec.  Cloud-init reconfigures the agent (write_files
            # + systemctl restart) during runcmd — once guest-exec works,
            # cloud-init is nearly done.
            #
            # We do NOT poll for marker files (boot-finished, result.json)
            # because some cloud-init configs disable cloud-init during
            # runcmd (touch /etc/cloud/cloud-init.disabled) which can
            # prevent those markers from being written.
            guest_exec_ok = False
            self.logger.info(
                "waiting for guest-exec to become available "
                "(cloud-init must reconfigure the agent first)...")

            exec_poll_interval = 5
            exec_attempts = max(
                1, self.cloudinit_guest_exec_timeout // exec_poll_interval)
            for attempt in range(exec_attempts):
                res = self._agent_command(GUEST_EXEC_PROBE)
                if res.ok:
                    guest_exec_ok = True
                    self.logger.info("guest-exec is available")
                    break
                if attempt == 0 and res.stderr and res.stderr.strip():
                    self.logger.debug(
                        f"guest-exec error: {res.stderr.strip()}")
                if attempt > 0 and attempt % 6 == 0:
                    self.logger.info(
                        f"still waiting for guest-exec... "
                        f"({attempt * exec_poll_interval}s / "
                        f"{self.cloudinit_guest_exec_timeout}s)")
                time.sleep(exec_poll_interval)

            if guest_exec_ok:
                # guest-exec availability means cloud-init has already
                # restarted the agent (via runcmd).  Now wait for the
                # remaining runcmd entries to finish.
                if marker:
                    self._await_done_marker(
                        self.cloudinit_done_timeout, started)
                else:
                    # without a marker there is nothing to check against, so
                    # fall back to a blind wait rather than failing a template
                    # that may be perfectly good. Only a marker that was asked
                    # for and never appeared is a hard failure
                    self.logger.warning(
                        "cloudinit_done_marker is not configured in the "
                        "template config — cloud-init completion cannot be "
                        "verified. Set it to a file path created by the last "
                        "runcmd entry to have boxman check it.")
                    self._wait_cloudinit_fallback()
            elif marker:
                # Rocky/RHEL boxes allow guest-exec only from their runcmd,
                # after the package step: a long update keeps it refused
                # well past cloudinit_guest_exec_timeout
                window = self._marker_window()
                self.logger.info(
                    f"guest-exec is still refused after "
                    f"{self.cloudinit_guest_exec_timeout}s: polling for the "
                    f"done marker for up to {window}s, until cloud-init "
                    f"allows guest-exec and writes it")
                self._await_done_marker(window, started)
            else:
                self.logger.warning(
                    "guest-exec unavailable after retries (some distros "
                    "like Rocky/RHEL blacklist it by default). "
                    "To fix: add BLOCK_RPCS= to /etc/sysconfig/qemu-ga "
                    "via cloud-init write_files and restart the agent.")
                self._wait_cloudinit_fallback()

        self._shutdown_template()
        return True

    def _wait_until_shut_off(self, attempts: int = 30, interval: int = 2) -> bool:
        """
        Poll ``domstate`` until the template VM is shut off.

        Returns:
            True once the domain reports "shut off", False when *attempts*
            run out.
        """
        return _wait_until_shut_off(
            self.virsh, self.template_name,
            timeout=attempts * interval, poll_interval=interval)

    def _shutdown_template(self) -> None:
        """
        Shut the template VM down, forcing it off if it will not go quietly.

        Called on the failure paths too. A template left *running* is worse
        than a failed one: ``create-templates`` then reports "already exists",
        and ``up`` skips creation and virt-clones a running domain.
        """
        self.logger.info("shutting down the template VM...")
        self.virsh.execute("shutdown", self.template_name, hide=True, warn=True)

        self.logger.info("waiting for VM to shut off...")
        if _shutdown_and_wait(self.virsh, self.template_name,
                              timeout=60, logger=self.logger):
            self.logger.info("VM is successfully shut off.")
        else:
            self.logger.warning(
                "VM did not shut off gracefully and the forced destroy "
                "did not settle either.")

    def _verify_dhcp_on_network(self) -> bool:
        """
        Verify that DHCP is enabled on the libvirt network backing this template.

        Parses the network XML and checks for a <dhcp> element with a <range>.

        Returns:
            True if DHCP is configured, False otherwise.
        """
        net_name = self.network
        result = self.virsh.execute(
            "net-dumpxml", net_name, hide=True, warn=True)
        if not result.ok:
            self.logger.warning(
                f"could not dump XML for network '{net_name}'")
            return False

        import xml.etree.ElementTree as ET
        try:
            root = ET.fromstring(result.stdout)
            dhcp_elem = root.find(".//dhcp/range")
            if dhcp_elem is not None:
                start = dhcp_elem.get("start", "?")
                end = dhcp_elem.get("end", "?")
                self.logger.info(
                    f"DHCP is enabled on network '{net_name}' "
                    f"(range {start} - {end})")
                return True
            else:
                self.logger.error(
                    f"DHCP is NOT configured on network '{net_name}'. "
                    f"The guest will not get an IP address. "
                    f"Add a <dhcp><range .../></dhcp> block to the network, "
                    f"or use a static IP in cloudinit_network_config.")
                return False
        except ET.ParseError as exc:
            self.logger.warning(f"failed to parse network XML: {exc}")
            return False

    #: Appended to the new disk and seed while they are built next to the
    #: files of the template they replace (#238). The old domain names the
    #: final paths, and ``undefine --remove-all-storage`` removes what it
    #: names, so the new files reach those paths only once it is gone.
    STAGED_SUFFIX = ".boxman-staged"

    def create_template(self, force: bool = False) -> bool:
        """
        Build the template VM, replacing an existing one when *force* is set.

        Returns:
            Whether it was built; a failure has been logged.

        Raises:
            TemplateError: its cloud-init was not seen to finish
                (:meth:`verify_and_shutdown`).
        """
        self.logger.status(f"creating cloud-init template: {self.template_name}")

        replacing = self._check_vm_exists()
        if replacing and not force:
            self.logger.error(
                f"template VM '{self.template_name}' already exists. "
                f"Use --force to delete and recreate it."
            )
            return False

        # Everything that can fail without touching an existing template
        # comes first. --force used to remove the template before any of it,
        # so a predictable error -- no DHCP, a base image that cannot be had,
        # a seed file that cannot be written -- left no template at all
        # (#238). The old one is removed only once the new disk and seed
        # are ready.

        # Resolve bridge device (auto-starts the network if needed)
        bridge_device = self._resolve_bridge()

        # Verify DHCP is available (fail fast rather than debug a silent
        # failure — without it the guest never gets an IP and the cloud-init
        # verification below would burn the full agent timeout for nothing)
        if not self.bridge:
            # only check when using a libvirt-managed network
            if not self._verify_dhcp_on_network():
                self.logger.error(
                    f"cannot create template '{self.template_name}': "
                    f"no DHCP on network '{self.network}' — see above")
                self._report_kept(replacing)
                return False

        template_dir = os.path.join(self.workdir, self.template_name)
        os.makedirs(template_dir, exist_ok=True)

        if self.image_path.startswith("oci://"):
            # An OCI ref has no meaningful file extension (and may contain a
            # ':tag'); name the pulled disk after the template + disk format.
            image_ext = f".{self.disk_format}"
        else:
            image_ext = os.path.splitext(self.image_path)[1] or f".{self.disk_format}"
        dst_image_path = os.path.join(template_dir, f"{self.template_name}{image_ext}")
        seed_iso_path = os.path.join(template_dir, "seed.iso")
        # a path virt-install cannot be given would fail the same way on
        # every run: refused before a base image is fetched for it
        try:
            for path in (dst_image_path, seed_iso_path):
                virt_install_path(path, self.template_name)
        except ProvisionError as exc:
            self.logger.error(
                f"cannot create template '{self.template_name}': {exc}")
            self._report_kept(replacing)
            return False
        staged = [dst_image_path + self.STAGED_SUFFIX,
                  seed_iso_path + self.STAGED_SUFFIX]

        installed = False
        # what this run staged and has not yet moved into place: once moved,
        # the names are free, and whatever appears there is not its own
        pending = list(staged)
        try:
            try:
                ready = self._build_staged(template_dir, *staged)
            except (OSError, ValueError) as exc:
                # a seed file that cannot be written, a password the hash
                # backend refuses (#238 review)
                self.logger.error(
                    f"cannot create template '{self.template_name}': {exc}")
                ready = False
            if not ready:
                self._report_kept(replacing)
                return False

            if replacing and not self._remove_old_template():
                return False

            try:
                os.replace(staged[0], dst_image_path)
                pending.remove(staged[0])
                os.replace(staged[1], seed_iso_path)
                pending.remove(staged[1])
            except OSError as exc:
                self.logger.error(
                    f"cannot put the new disk and seed of template "
                    f"'{self.template_name}' in place: {exc}")
            else:
                installed = self._install_template(
                    dst_image_path, seed_iso_path, bridge_device)
        except TemplateError:
            # cloud-init was not seen to finish: the caller reports why
            if replacing:
                self._report_removed()
            raise
        finally:
            # on every way out, what is still staged was not used
            self._discard(pending)
        if not installed and replacing:
            self._report_removed()
        return installed

    def _build_staged(self, template_dir: str, staged_image: str,
                      staged_seed: str) -> bool:
        """
        Build the new disk and cloud-init seed under their staged names.

        Returns:
            Whether both are ready; a step that fails has logged why.
        """
        # an interrupted run leaves its staged files behind
        self._discard([staged_image, staged_seed])
        if not self.copy_base_image(staged_image):
            return False

        # Resize the disk image if a target size was specified
        if self.disk_size:
            if not self._resize_disk_image(staged_image, self.disk_size):
                return False

        nocloud_dir = self.prepare_nocloud_dir(template_dir)
        return self.build_seed_iso(nocloud_dir, staged_seed)

    def _discard(self, paths: list[str]) -> None:
        """Remove what was staged, best-effort: it is never the template."""
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.logger.warning(f"could not remove {path}: {exc}")

    def _report_kept(self, replacing: bool) -> None:
        if replacing:
            self.logger.error(
                f"the existing template '{self.template_name}' was left as "
                f"it was")

    def _report_removed(self) -> None:
        """Say what is there once a failure follows the old template's removal."""
        present = self._domain_present()
        if present is None:
            self.logger.error(
                f"the previous template '{self.template_name}' was removed "
                f"before this step, and whether a replacement is defined "
                f"could not be determined (libvirt did not answer): check "
                f"with 'virsh list --all' before rebuilding it")
        elif present:
            # a replacement that failed its cloud-init check and could not
            # be undefined (_set_aside) is still there, shut off
            self.logger.error(
                f"the previous template '{self.template_name}' was removed "
                f"before this step; its replacement is defined but did not "
                f"complete, and is kept for inspection: rebuild it with "
                f"create-templates --force")
        else:
            self.logger.error(
                f"the previous template '{self.template_name}' was removed "
                f"before this step, and no replacement is defined: run "
                f"create-templates again to build it")

    def _remove_old_template(self) -> bool:
        """
        Destroy and undefine the template being replaced, with its storage.

        Returns:
            Whether it is gone; when not, the reason has been logged.
        """
        self.logger.warning(
            f"template VM '{self.template_name}' exists, and its "
            f"replacement is ready: removing it (--force was specified)")
        self.virsh.execute(
            "destroy", self.template_name, hide=True, warn=True)
        # undefine fails while QEMU is still tearing the domain down,
        # and the virt-install below would then die with "domain
        # already exists" — wait for shut-off before removing it
        if not self._wait_until_shut_off():
            self.logger.error(
                f"template VM '{self.template_name}' did not shut off "
                f"after destroy — refusing to recreate it")
            return False
        undefine = self.virsh.execute(
            "undefine", self.template_name,
            "--remove-all-storage", hide=True, warn=True)
        if not undefine.ok:
            self.logger.error(
                f"failed to undefine template VM "
                f"'{self.template_name}': {undefine.stderr}")
            return False
        self.logger.info(
            f"template VM '{self.template_name}' has been removed")
        return True

    def _set_aside(self, disk_path: str) -> str:
        """
        Undefine the template domain whose cloud-init was not seen to finish,
        keep its disk, and say what is left.

        A defined domain is a built template to ``up``, ``provision`` and
        ``update``: they skip building it and clone it. Kept for inspection,
        a half-built template was cloned by the next run, with the ssh
        refusals that made it worth inspecting. The disk stays at its path
        for offline inspection (``virt-cat -a``), and the next build of the
        template replaces it.
        """
        undefine = self.virsh.execute(
            "undefine", self.template_name, hide=True, warn=True)
        if undefine.ok:
            return (f"its domain was undefined, so nothing clones it, and its "
                    f"disk is kept for inspection at {disk_path}")
        return (f"its domain could not be undefined "
                f"({(undefine.stderr or '').strip()}): undefine "
                f"'{self.template_name}' with virsh before the next up, which "
                f"would clone it")

    def _install_template(self, dst_image_path: str, seed_iso_path: str,
                          bridge_device: str | None) -> bool:
        """
        Define and boot the template from its disk and seed, then verify it.

        Returns:
            Whether the template was built; a failure before the guest booted
            has been logged.

        Raises:
            TemplateError: its cloud-init was not seen to finish. The domain
                has been undefined, its disk kept (:meth:`_set_aside`).
        """
        self.logger.info("running virt-install to create template VM...")

        try:
            # Build the command using VirtInstallCommand which handles
            # command_path, sudo, URI, and runtime wrapping.
            # We use build_command + _wrap_for_runtime manually because
            # virt-install needs two --disk flags (not supported by kwargs).
            parts = []
            if self.virt_install.tool_needs_sudo():
                parts.append("sudo")
            parts.append(self.virt_install.command_path)
            parts.append(f"--connect={shlex.quote(self.virt_install.uri)}")
            parts.append(f"--name={shlex.quote(self.template_name)}")
            parts.append(f"--memory={self.memory}")
            parts.append(f"--vcpus={self.vcpus}")
            parts.append(f"--os-variant={shlex.quote(self.os_variant)}")
            parts.append("--import")
            # each path quoted for virt-install's parser, then for the
            # shell: a comma in the workdir ended `path=` there
            disk = virt_install_path(dst_image_path, self.template_name)
            seed = virt_install_path(seed_iso_path, self.template_name)
            parts.append(f"--disk=path={shlex.quote(disk)},format={self.disk_format},bus=virtio,discard=unmap")
            parts.append(f"--disk=path={shlex.quote(seed)},device=cdrom")

            # Use bridge device directly if resolved, otherwise fall back to network name
            if bridge_device:
                parts.append(f"--network=bridge={shlex.quote(bridge_device)},model=virtio")
            else:
                parts.append(f"--network=network={shlex.quote(self.network)},model=virtio")

            parts.append("--graphics=vnc")
            parts.append("--video=virtio")
            parts.append("--channel=unix,target_type=virtio,name=org.qemu.guest_agent.0")
            parts.append("--noautoconsole")

            cmd = " ".join(parts)
            cmd = self.virt_install._wrap_for_runtime(cmd)

            self.logger.info(f"executing: {cmd}")
            result = _shell_run(cmd, hide=True, warn=True)
            if not result.ok:
                self.logger.error(f"virt-install failed: {result.stderr}")
                return False
        except Exception as exc:
            self.logger.error(f"virt-install error: {exc}")
            return False

        # Verify the VM is up and healthy, then shut it down
        try:
            self.verify_and_shutdown()
        except TemplateError as exc:
            raise TemplateError(
                f"{exc}; {self._set_aside(dst_image_path)}") from exc

        # Eject the seed ISO from the template's persistent config.
        # The VM is now shut off, so cloud-init has finished and the cdrom
        # is no longer needed.  Removing it here ensures that VMs cloned
        # from this template are created without the cdrom, eliminating
        # qcow2-overlay and tray-lock issues during snapshot operations.
        blklist = self.virsh.execute(
            "domblklist", self.template_name, "--details", warn=True)
        if blklist.ok:
            for row in parse_domblklist(blklist.stdout):
                if row.device == 'cdrom' and row.source is not None:
                    target, source = row.target, row.source
                    if os.path.basename(source).startswith('seed'):
                        self.logger.info(
                            f"ejecting seed cdrom '{target}' from template "
                            f"'{self.template_name}' (was: {source})")
                        self.virsh.execute(
                            "change-media", self.template_name, target,
                            "--eject", "--config",
                            warn=True)

        self.logger.status(f"template VM '{self.template_name}' created successfully")
        self.logger.info(f"  disk image: {dst_image_path}")
        return True

    @staticmethod
    def hash_password(plain_password: str) -> str:
        """Hash a plain-text password using SHA-512 for use in cloud-init passwd field.

        Delegates to :func:`boxman.images.cloudinit_presets.hash_password`
        so the ``crypt`` dependency lives in one place (see Phase 2.7).
        """
        return _hash_password(plain_password)
