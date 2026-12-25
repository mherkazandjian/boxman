"""
Abstract base for runtime environments.
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any


class RuntimeBase(ABC):
    """
    A runtime wraps provider commands so they execute in the right place.

    What differs between runtimes beyond the wrapping is declared here, as
    facts and as hooks that do nothing by default, so that callers ask the
    runtime instead of testing which one it is.
    """

    #: Whether commands under this runtime see this host's files as boxman
    #: does. Where they do not, a directory boxman needs has to be made
    #: where the commands run as well, the project's workdirs have to be
    #: brought there, and a file only this host has cannot be used.
    shares_host_filesystem: bool = True

    #: Whether a command under this runtime runs as root whoever runs
    #: boxman, so that it never needs a ``sudo`` in front.
    runs_as_root: bool = False

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}

    @abstractmethod
    def wrap_command(self, command: str,
                     pass_env: Sequence[str] | None = None) -> str:
        """
        Wrap *command* for execution in this runtime.

        For a local runtime this is a no-op; for docker-compose it
        prefixes ``docker exec <container> bash -c '...'``.

        *pass_env* names environment variables the command needs that must
        survive the wrapping. A local command inherits the environment, so
        the local runtime ignores it; a containerised one does not, so the
        docker runtime forwards each name. It exists so a secret can be
        handed over out of band rather than on the argv.
        """

    @property
    @abstractmethod
    def name(self) -> str:
        """Short identifier, e.g. 'local' or 'docker-compose'."""

    def ensure_ready(self) -> None:  # noqa: B027 - intentional no-op default; local runtime needs no setup
        """
        Ensure the runtime environment is up and ready to accept commands.

        The default implementation is a no-op (local runtime needs nothing).
        Subclasses like DockerComposeRuntime override this to start
        containers and verify health.
        """

    def bind_project(self, conf_path: str,  # noqa: B027 - intentional no-op default; the local runtime serves any project
                     config: dict[str, Any] | None,
                     allow_recreate: bool | None = None) -> None:
        """
        Tell the runtime which project it is to serve, before it is used.

        The default does nothing: a runtime that runs commands on this host
        has nothing to scope to one project. A runtime that keeps something
        per project (the docker runtime: a container, volumes, a network)
        takes what it needs from here.

        Args:
            conf_path: The project's ``conf.yml``, as given.
            config: The project's configuration, or None when the command
                has none (``import-image``).
            allow_recreate: Whether the command is one that may replace
                what the runtime keeps for the project while guests run in
                it. None leaves the runtime's own setting as it is.
        """

    def may_hold_vms(self) -> bool:
        """
        Whether VMs of the project it is bound to may be there, as far as
        that can be told before it is started, and running nothing. False
        only when none can be: ``up`` then provisions, and makes
        ``provision``'s checks of the config before the start.

        True by default: only this host's libvirt knows what it has.
        """
        return True

    def inject_into_provider_config(
        self, provider_config: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Return a **copy** of *provider_config* enriched with runtime
        information so that ``LibVirtCommandBase`` (and friends) can
        use it transparently.
        """
        cfg = provider_config.copy()
        cfg["runtime"] = self.name
        return cfg
