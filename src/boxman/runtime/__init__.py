"""
Runtime environments for boxman.

A *runtime* controls **where** provider commands are executed:
  - ``local``           – directly on the host (default)
  - ``docker-compose``  – inside a boxman docker-compose container; also
                          spelled ``docker``

Each runtime registers a :class:`RuntimeSpec` under the name it goes by
itself. Code outside ``runtime/`` asks the registry, or the runtime it
holds; it does not compare names or spell the alias out again.
"""

from __future__ import annotations

from dataclasses import dataclass

from boxman.exceptions import ConfigError
from boxman.runtime.base import RuntimeBase
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.runtime.local import LocalRuntime


@dataclass(frozen=True)
class RuntimeSpec:
    """One runtime: its class, and the other names it can be asked for by."""

    #: the runtime's class; called with ``create_runtime``'s keyword arguments
    factory: type[RuntimeBase]

    #: other spellings a user may give. Sessions and the runtime itself only
    #: ever use the name it is registered under.
    aliases: tuple[str, ...] = ()

    @property
    def shares_host_filesystem(self) -> bool:
        """See :attr:`RuntimeBase.shares_host_filesystem`."""
        return self.factory.shares_host_filesystem

    @property
    def runs_as_root(self) -> bool:
        """See :attr:`RuntimeBase.runs_as_root`."""
        return self.factory.runs_as_root


#: runtime name -> its spec. The name is the one the runtime reports
#: (``RuntimeBase.name``) and the one a provider config carries.
RUNTIMES: dict[str, RuntimeSpec] = {
    "local": RuntimeSpec(LocalRuntime),
    "docker-compose": RuntimeSpec(DockerComposeRuntime, aliases=("docker",)),
}

#: the runtime used when none is named
DEFAULT_RUNTIME = "local"


def runtime_names() -> list[str]:
    """Every name a runtime can be asked for by: each runtime's aliases,
    then its own name."""
    return [name for own, spec in RUNTIMES.items()
            for name in (*spec.aliases, own)]


def canonical_runtime_name(name):
    """
    The name of the runtime *name* asks for.

    An alias gives the runtime's own name. Anything else is returned as it
    is, whether a runtime goes by it or not, so a name boxman does not know
    stays recognisable in whatever is said about it. Names are matched as
    written: ``Docker`` is not ``docker``.
    """
    for own, spec in RUNTIMES.items():
        if name in spec.aliases:
            return own
    return name


def shares_host_filesystem(name) -> bool:
    """
    Whether commands under the runtime *name* asks for see this host's
    files (:attr:`RuntimeBase.shares_host_filesystem`).

    For code that has the runtime's name and not the runtime. A name no
    runtime goes by does not share them: it is not taken for the local one.
    """
    spec = RUNTIMES.get(canonical_runtime_name(name))
    return spec is not None and spec.shares_host_filesystem


def create_runtime(name: str, **kwargs) -> RuntimeBase:
    """
    Factory: return a runtime instance for the given name.

    Args:
        name: A runtime's name or one of its aliases (see
            :func:`runtime_names`).
        **kwargs: Passed to the runtime constructor.

    Returns:
        A RuntimeBase subclass instance.

    Raises:
        ConfigError: If the runtime name is unknown.
    """
    spec = RUNTIMES.get(canonical_runtime_name(name))
    if spec is None:
        raise ConfigError(
            f"unknown runtime '{name}', supported: {', '.join(runtime_names())}"
        )
    return spec.factory(**kwargs)
