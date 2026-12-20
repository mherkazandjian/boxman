"""
:class:`VirtualBoxSession` — the VirtualBox provider session.

This is the rewritten, first-class successor to the non-functional legacy
``boxman.virtualbox.vboxmanage.Virtualbox``. It structurally satisfies the
:class:`boxman.abstract.providers.ProviderSession` protocol, the config
surface every session has, and it names each operation the manager drives
:class:`~boxman.providers.libvirt.session.LibVirtSession` with, so the manager
drives it the same way.

Phase 1 status (skeleton / consolidation):

* **Real now** — the config surface (``provider_config`` / ``uri`` /
  ``use_sudo`` + setters, ``update_provider_config``), inherited from the
  shared :class:`~boxman.providers.session_base.SessionConfigMixin`, and a
  side-effect-free constructor. The legacy ``__init__`` eagerly shelled out
  (``vboxmanage natnetwork list``) and raised ``FileNotFoundError`` on any host
  without VirtualBox installed; this one touches nothing external.
* **No-op now** — ``update_provider_config_with_runtime`` (VirtualBox only
  supports the ``local`` runtime, so there is no runtime metadata to inject;
  the mixin default is a no-op).
* **Not built yet** — every per-VM / network / snapshot / storage operation
  the manager asks for. Each is named in :class:`VirtualBoxSession` with the
  phase it lands in, and raises :class:`VirtualBoxNotImplementedError`. Real
  provisioning is built on top of :mod:`boxman.providers.virtualbox.commands`
  in subsequent phases, each of which adds the modules it needs.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NoReturn

from boxman.exceptions import BoxmanError
from boxman.providers.session_base import SessionConfigMixin


class VirtualBoxNotImplementedError(BoxmanError):
    """
    An operation the VirtualBox provider does not have yet.

    As a :class:`~boxman.exceptions.BoxmanError` it ends the command the way
    every other refusal does, as one line and exit 2. That line is all the
    user is told, so it names the operation, the phase it lands in, and that
    the provider as a whole is not functional yet.
    """

    def __init__(self, operation: str, phase: int) -> None:
        super().__init__(operation, phase)
        #: str: the session operation that was asked for
        self.operation = operation
        #: int: the phase of the re-introduction that builds it
        self.phase = phase

    def __str__(self) -> str:
        return (f"VirtualBox provider: {self.operation} lands in Phase "
                f"{self.phase} — the virtualbox provider is Phase 1 "
                f"(config surface only, non-functional)")


class _NotBuiltYet:
    """
    An operation of the session that lands in *phase*: asking for it gives
    something callable, and calling that raises
    :class:`VirtualBoxNotImplementedError` naming the operation.

    The operations are listed one by one in :class:`VirtualBoxSession`, not
    answered by a catch-all: the manager asks sessions what they have with
    ``hasattr``, so a session has to have exactly the names it means to and
    no others.
    """

    def __init__(self, phase: int) -> None:
        self.phase = phase
        self.operation = ''

    def __set_name__(self, owner: type, name: str) -> None:
        self.operation = name

    def __get__(self, session: Any, owner: type | None = None,
                ) -> Callable[..., NoReturn]:
        def not_built_yet(*args: Any, **kwargs: Any) -> NoReturn:
            raise VirtualBoxNotImplementedError(self.operation, self.phase)
        return not_built_yet


class VirtualBoxSession(SessionConfigMixin):
    """A live session against the VirtualBox (VBoxManage) backend."""

    provider_key = 'virtualbox'
    #: VirtualBox has no libvirt-style connection URI; the property exists
    #: to satisfy the provider protocol and defaults to an empty string.
    default_uri = ''

    # Every operation below is one the manager calls or asks for with
    # ``hasattr``, but destroy_network: the ``ProviderSession`` protocol
    # asked for it until it was cut to the config surface, and it is kept
    # with the other networking of Phase 3. A phase that builds one replaces
    # its line with the real method.

    # --- image import -------------------------------------------------------
    import_image = _NotBuiltYet(5)

    # --- networking ---------------------------------------------------------
    define_network = _NotBuiltYet(3)
    destroy_network = _NotBuiltYet(3)
    remove_network = _NotBuiltYet(3)

    # --- VM lifecycle -------------------------------------------------------
    clone_vm = _NotBuiltYet(2)
    vm_exists = _NotBuiltYet(2)
    template_disks_present = _NotBuiltYet(2)
    destroy_vm = _NotBuiltYet(2)
    vm_storage_devices = _NotBuiltYet(2)
    start_vm = _NotBuiltYet(2)
    set_boot_order = _NotBuiltYet(2)
    restore_boot_order = _NotBuiltYet(2)
    wait_for_ssh = _NotBuiltYet(2)
    eject_cdrom = _NotBuiltYet(2)

    # --- VM configuration ---------------------------------------------------
    configure_vm_cpu_memory = _NotBuiltYet(2)
    configure_vm_memballoon = _NotBuiltYet(2)
    configure_vm_network_interfaces = _NotBuiltYet(2)
    configure_vm_disks = _NotBuiltYet(2)
    configure_vm_cdroms = _NotBuiltYet(2)
    configure_vm_shared_folders = _NotBuiltYet(2)
    get_vm_ip_addresses = _NotBuiltYet(2)

    # --- update operations (for `boxman update`) ----------------------------
    shutdown_and_wait = _NotBuiltYet(2)
    update_vm_cpu_memory = _NotBuiltYet(2)
    update_vm_disks = _NotBuiltYet(2)
    update_vm_cdroms = _NotBuiltYet(2)
    update_vm_shared_folders = _NotBuiltYet(2)

    # --- control ------------------------------------------------------------
    suspend_vm = _NotBuiltYet(2)
    resume_vm = _NotBuiltYet(2)
    save_vm = _NotBuiltYet(2)
    restore_vm = _NotBuiltYet(2)

    # --- snapshots ----------------------------------------------------------
    snapshot_take = _NotBuiltYet(4)
    snapshot_list = _NotBuiltYet(4)
    snapshot_restore = _NotBuiltYet(4)
    snapshot_delete = _NotBuiltYet(4)
    snapshot_log_data = _NotBuiltYet(4)
    get_latest_snapshot = _NotBuiltYet(4)
    validate_snapshot = _NotBuiltYet(4)
    compress_snapshots_memory = _NotBuiltYet(4)

    # --- storage ------------------------------------------------------------

    @property
    def storage(self) -> NoReturn:
        # not an operation but the object that has them: refused when asked
        # for, not when called
        raise VirtualBoxNotImplementedError('storage', 6)
