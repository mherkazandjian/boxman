"""
Provider registry: what boxman knows about each provider.

Each provider registers a :class:`ProviderSpec`: the factory that builds its
live session from a project configuration, and the facts the rest of boxman
needs without building one. Code outside ``providers/`` asks the spec; it
does not compare the provider's name. The runtimes have the same kind of
registry in :mod:`boxman.runtime`.

Factories import their session class lazily so that importing
``boxman.providers`` (or a sibling provider package) never drags in the
dependencies of every other provider.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from boxman.abstract.providers import ProviderSession


def _libvirt_session(config: dict[str, Any]) -> ProviderSession:
    from boxman.providers.libvirt.session import LibVirtSession
    return LibVirtSession(config)


def _virtualbox_session(config: dict[str, Any]) -> ProviderSession:
    from boxman.providers.virtualbox.session import VirtualBoxSession
    return VirtualBoxSession(config)


def _docker_compose_session(config: dict[str, Any]) -> ProviderSession:
    from boxman.providers.docker_compose.session import DockerComposeSession
    return DockerComposeSession(config)


def _libvirt_app_defaults() -> dict[str, Any]:
    """libvirt's block of the default ``boxman.yml``: the system's libvirt
    over its tools as found on ``PATH``, with no sudo."""
    return {
        "uri": "qemu:///system",
        "use_sudo": False,
        "verbose": False,
        "virt_install_cmd": shutil.which("virt-install") or "virt-install",
        "virt_clone_cmd": shutil.which("virt-clone") or "virt-clone",
        "virt_sysprep_cmd": shutil.which("virt-sysprep") or "virt-sysprep",
        "virt_sysprep_timeout": 300,
        "virsh_cmd": shutil.which("virsh") or "virsh",
    }


#: What a provider may be able to do beyond bringing a cluster up, down and
#: away, each by the name a verb asks for it by (``Verb.capability`` in
#: ``scripts/app.py``). A provider's spec names the ones it has.
CAPABILITIES = frozenset({
    # take, list, restore and delete a snapshot
    'snapshots',
    # snapshots that build on one another, as libvirt's overlays do: their
    # log, collapsing them, pruning what none of them refers to any more
    'snapshot-chains',
    # networks of the cluster's own, defined and reconciled
    'networks',
    # a change of the config applied to units that are already there
    'update',
    # the space the units' disks take: measured, trimmed, compacted
    'storage',
    # templates and imported images to make units from
    'images',
    # installing a guest: booting it from the network (``pxe-boot``), and
    # ejecting its install-only media once the install is done
    'install-media',
    # which of its clusters' VMs exist, and the state of each, read from the
    # provider: what ``up`` decides from, what ``ps`` shows, and what
    # confirms a teardown. A provider that manages a cluster as a whole
    # answers for its units with its own cluster verbs
    'units',
})


@dataclass(frozen=True)
class ProviderSpec:
    """
    One provider: how its session is built, and what is true of it whether
    or not one is.

    These are the facts boxman enforces, not a wish list: a provider gains
    a runtime or a config version here when the code can carry it.
    """

    #: builds a live session from the (already enriched) configuration
    factory: Callable[[dict[str, Any]], ProviderSession]

    #: what the provider manages a cluster as: ``'vm'``, one unit at a time,
    #: each with a lifecycle of its own; or ``'cluster'``, as a whole
    scope: str

    #: the key a cluster's units are under in the config the provider is
    #: given: ``'vms'`` or ``'boxes'``
    unit_key: str

    #: the runtimes it runs under, by the names the runtimes go by
    #: themselves (:data:`boxman.runtime.RUNTIMES`), not their aliases
    runtimes: frozenset[str]

    #: the config versions it is wired for
    config_versions: frozenset[str]

    #: its block of the default ``boxman.yml``, for a provider that has one
    app_defaults: Callable[[], dict[str, Any]] | None = None

    #: which of :data:`CAPABILITIES` it has. A verb that needs one is
    #: refused for a project none of whose selected clusters has it, before
    #: anything runs, whatever sessions were built
    capabilities: frozenset[str] = frozenset()


#: provider-type name -> its spec. The order is the one ``--provider``
#: lists them in.
PROVIDERS: dict[str, ProviderSpec] = {
    'libvirt': ProviderSpec(
        factory=_libvirt_session, scope='vm', unit_key='vms',
        runtimes=frozenset({'local', 'docker-compose'}),
        config_versions=frozenset({'1.0', '2.0'}),
        app_defaults=_libvirt_app_defaults,
        capabilities=frozenset({'snapshots', 'snapshot-chains', 'networks',
                                'update', 'storage', 'images',
                                'install-media', 'units'})),
    # a host-local hypervisor: VBoxManage cannot be driven through a
    # container. Not wired for config version 2.0 yet. Phase 1 is the config
    # surface only, so it has no capability yet.
    'virtualbox': ProviderSpec(
        factory=_virtualbox_session, scope='vm', unit_key='vms',
        runtimes=frozenset({'local'}),
        config_versions=frozenset({'1.0'})),
    # shells out to `docker compose` on the host. The docker-compose
    # *runtime* is libvirt in a container, a different axis. Its clusters
    # consume ``boxes:``, which version 1.0 ignores.
    'docker-compose': ProviderSpec(
        factory=_docker_compose_session, scope='cluster', unit_key='boxes',
        runtimes=frozenset({'local'}),
        config_versions=frozenset({'2.0'}),
        # a snapshot is an image of each container (``docker commit``):
        # there is no chain of them
        capabilities=frozenset({'snapshots'})),
}


def provider_spec(provider_type: Any) -> ProviderSpec | None:
    """
    The spec registered for *provider_type*, or None when there is none.

    For a caller holding a name out of a config, which may be anything a
    user wrote there: a value that is not a string is no provider's name.
    """
    if not isinstance(provider_type, str):
        return None
    return PROVIDERS.get(provider_type)


def create_session(provider_type: str, config: dict[str, Any]) -> ProviderSession:
    """
    Create a live session for *provider_type* from *config*.

    Args:
        provider_type: A key of :data:`PROVIDERS` (e.g. ``libvirt``).
        config: The (already enriched) configuration dict handed to the
            session constructor.

    Returns:
        The constructed provider session.

    Raises:
        ValueError: If *provider_type* is not a registered provider.
    """
    try:
        spec = PROVIDERS[provider_type]
    except KeyError:
        supported = ', '.join(sorted(PROVIDERS))
        raise ValueError(
            f"unknown provider type: '{provider_type}' "
            f"(supported: {supported})"
        ) from None
    return spec.factory(config)


def merge_provider_configs(global_config: dict[str, Any],
                           local_config: dict[str, Any]) -> dict[str, Any]:
    """
    Merge global (app-level) and local (project-level) provider configs.

    This is the single merge implementation used by every code path that
    combines boxman.yml ``providers:`` settings with a project's
    ``provider:`` block (CLI session creation, ``show_conf``, and the
    manager's one-off virsh probes).

    Scalar keys: local overrides global (standard dict.update behaviour).

    ``sudo_skip_commands`` / ``force_sudo_commands``: per-command merging.
    If a command appears in a local list it is removed from the opposite
    global list so that the local setting wins.  Commands that only appear
    in the global lists are preserved.
    """
    merged = global_config.copy()
    # pull out the sudo command lists before the scalar update clobbers them
    g_skip = set(global_config.get('sudo_skip_commands', []))
    g_force = set(global_config.get('force_sudo_commands', []))
    l_skip = set(local_config.get('sudo_skip_commands', []))
    l_force = set(local_config.get('force_sudo_commands', []))

    # scalar overrides
    merged.update(local_config)

    # per-command merge: local wins over global for any given command
    all_local = l_skip | l_force
    final_skip = (g_skip - all_local) | l_skip
    final_force = (g_force - all_local) | l_force
    # if a command ended up in both after merge, force wins
    final_skip -= final_force

    merged['sudo_skip_commands'] = sorted(final_skip)
    merged['force_sudo_commands'] = sorted(final_force)
    return merged


def effective_provider_config(
        provider_type: str,
        app_providers: dict[str, Any],
        project_providers: dict[str, Any],
        add_runtime: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """
    The configuration a provider's session works with.

    boxman.yml's block for the provider is the default. The runtime adds
    the keys that tell the provider's commands where they run, and the
    project's block is laid over that with :func:`merge_provider_configs`:
    what the project sets wins, the runtime's keys included.

    A provider with no block in a section has an empty one. A block is
    otherwise taken as it is written, so one left empty (``libvirt:`` with
    nothing under it) fails here; a caller that takes it for an empty block
    passes it as one.

    Args:
        provider_type: The provider's name.
        app_providers: The ``providers:`` section of boxman.yml.
        project_providers: The ``provider:`` section of the project config.
        add_runtime: Returns a copy of a provider block with the runtime's
            keys added (``BoxmanManager.get_provider_config_with_runtime``).
            It is called once the app config's block is read and before the
            project's is, so of two faults the earlier one is reported.

    Returns:
        The merged block.
    """
    with_runtime = add_runtime(app_providers.get(provider_type, {}))
    return merge_provider_configs(
        with_runtime, project_providers.get(provider_type, {}))


def primary_provider_type(config: dict[str, Any] | None) -> str:
    """
    Return the project's primary provider type.

    The primary provider is the first key under the top-level
    ``provider:`` mapping of the project config; projects without a
    ``provider:`` section default to ``libvirt``. With config schema
    v2.0, clusters may override this with their own provider — this
    function returns the project-wide default.
    """
    providers = list(((config or {}).get('provider') or {}).keys())
    return providers[0] if providers else 'libvirt'
