"""
Protocol that describes what every provider session has.

``LibVirtSession``, ``VirtualBoxSession`` and ``DockerComposeSession``
share one thing, the config surface: a mutable ``provider_config``, ``uri``,
``use_sudo``, ``update_provider_config``, and the two hooks the manager calls
on every session, ``update_provider_config_with_runtime`` and
``validate_provider_config``, all from
:class:`boxman.providers.session_base.SessionConfigMixin`. That is the
protocol, so code annotated with it type-checks against any session, and the
manager calls the hooks without asking whether a session has them. It is
structural (duck-typed), not an inheritance contract.

The rest differs by provider and is not here. A provider that manages a
cluster one VM at a time (libvirt) has the per-VM methods the manager drives
it with: ``clone_vm``, ``start_vm``, ``teardown_vm`` and the rest. One that
manages a cluster as a whole (docker-compose) has its cluster verbs:
``up_cluster``, ``down_cluster`` and the rest. What a provider can do beyond
that is a capability in its spec (``ProviderSpec.capabilities``), and a
sub-command that needs one no selected cluster's provider has is refused
before anything runs. A session needs no method that only raises to satisfy
this protocol.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ProviderSession(Protocol):
    """A live session against a provider: what every one has.

    Every concrete session (e.g. ``LibVirtSession``) satisfies this
    protocol by attribute/method shape, so ``isinstance(x, ProviderSession)``
    works at runtime and ``x: ProviderSession`` type-checks statically.
    """

    # --- config surface -----------------------------------------------------
    provider_config: dict[str, Any]
    uri: str
    use_sudo: bool

    def update_provider_config(self, new_config: dict[str, Any]) -> None: ...

    # --- hooks the manager calls on every session ---------------------------
    def update_provider_config_with_runtime(self) -> None: ...

    def validate_provider_config(self) -> None: ...
