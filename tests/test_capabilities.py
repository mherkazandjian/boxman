"""
What a provider can do beyond bringing a cluster up and down
(``ProviderSpec.capabilities``).
"""

from __future__ import annotations

import pytest

from boxman.providers import CAPABILITIES, PROVIDERS


class TestTheFacts:

    def test_the_capabilities_there_are(self):
        assert CAPABILITIES == {"snapshots", "snapshot-chains", "networks",
                                "update", "storage", "images"}

    def test_what_each_provider_has(self):
        assert {name: spec.capabilities for name, spec in PROVIDERS.items()} == {
            "libvirt": CAPABILITIES,
            "virtualbox": frozenset(),
            "docker-compose": frozenset({"snapshots"}),
        }

    @pytest.mark.parametrize("name", sorted(PROVIDERS))
    def test_a_spec_names_only_capabilities_there_are(self, name):
        capabilities = PROVIDERS[name].capabilities
        assert isinstance(capabilities, frozenset)
        assert capabilities <= CAPABILITIES
