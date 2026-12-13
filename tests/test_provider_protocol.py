"""
Unit tests for the Protocol contract in boxman.abstract.providers.

The protocol is what every provider session has: the config surface. It is
``runtime_checkable``, so ``isinstance`` works; these tests pin its members
from both sides, so that a member dropped from a session, or one added to
the protocol that a session does not have, fails loudly.
"""

from __future__ import annotations

import pytest

from boxman.abstract.providers import ProviderSession
from boxman.providers.docker_compose.session import DockerComposeSession
from boxman.providers.libvirt.session import LibVirtSession
from boxman.providers.virtualbox.session import VirtualBoxSession

pytestmark = pytest.mark.unit


def _duck(*leave_out: str) -> object:
    """An object with the config surface, less *leave_out*, and nothing
    else."""
    members = {
        "provider_config": {},
        "uri": "",
        "use_sudo": False,
        "update_provider_config": lambda self, new_config: None,
        "update_provider_config_with_runtime": lambda self: None,
        "validate_provider_config": lambda self: None,
    }
    for name in leave_out:
        del members[name]
    return type("Duck", (), members)()


class TestProviderSessionProtocol:

    def test_libvirt_session_satisfies_protocol(self):
        session = LibVirtSession(config={"provider": {"libvirt": {}}})
        # Protocol instance check for attributes + methods defined in the shape
        assert isinstance(session, ProviderSession)

    def test_virtualbox_session_satisfies_protocol(self):
        session = VirtualBoxSession(config={"provider": {"virtualbox": {}}})
        assert isinstance(session, ProviderSession)

    def test_docker_compose_session_satisfies_protocol(self):
        """With none of the per-VM methods: it manages a cluster as a
        whole."""
        session = DockerComposeSession(config={"provider": {"docker-compose": {}}})
        assert isinstance(session, ProviderSession)

    def test_arbitrary_object_does_not_satisfy_protocol(self):
        class NotASession:
            pass

        assert not isinstance(NotASession(), ProviderSession)

    def test_minimal_duck_typed_object_satisfies_protocol(self):
        """The config surface is all it asks for: no per-VM, network or
        snapshot method."""
        assert isinstance(_duck(), ProviderSession)

    def test_missing_method_fails_isinstance(self):
        """If someone removes a member from a session, the check must flip
        to False — pins the public contract surface."""
        assert not isinstance(_duck("update_provider_config"), ProviderSession)

    @pytest.mark.parametrize("missing", ["provider_config", "uri", "use_sudo"])
    def test_missing_attribute_fails_isinstance(self, missing):
        assert not isinstance(_duck(missing), ProviderSession)

    @pytest.mark.parametrize("missing", ["update_provider_config_with_runtime",
                                         "validate_provider_config"])
    def test_missing_hook_fails_isinstance(self, missing):
        """The manager calls both on every session without asking whether it
        has them."""
        assert not isinstance(_duck(missing), ProviderSession)

    @pytest.mark.parametrize("cls", [DockerComposeSession, VirtualBoxSession])
    def test_a_provider_with_nothing_of_its_own_does_nothing_in_the_hooks(self, cls):
        session = cls(config={"provider": {cls.provider_key: {"uri": "x"}}})
        assert session.update_provider_config_with_runtime() is None
        assert session.validate_provider_config() is None
        assert session.provider_config == {"uri": "x"}
