"""
The provider and runtime registries: what each entry says, and that the two
agree.

The rest of boxman asks these instead of comparing names, so what they say
is behaviour. What the answers lead to at the command line is pinned in
``test_provider_runtime_pairs.py``.
"""

from __future__ import annotations

import dataclasses
import shutil

import pytest

from boxman.exceptions import ConfigError
from boxman.providers import PROVIDERS, ProviderSpec, create_session, provider_spec
from boxman.runtime import (
    DEFAULT_RUNTIME,
    RUNTIMES,
    canonical_runtime_name,
    create_runtime,
    runtime_names,
)
from boxman.runtime.docker_compose import DockerComposeRuntime
from boxman.runtime.local import LocalRuntime
from boxman.scripts.cli_parser import SUPPORTED_PROVIDERS

# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

#: provider -> scope, unit key, runtimes, config versions, has app defaults
PROVIDER_FACTS = {
    "libvirt": ("vm", "vms", {"local", "docker-compose"}, {"1.0", "2.0"}, True),
    "virtualbox": ("vm", "vms", {"local"}, {"1.0"}, False),
    "docker-compose": ("cluster", "boxes", {"local"}, {"2.0"}, False),
}


class TestProviderSpecs:

    def test_the_providers_in_the_order_the_cli_offers_them(self):
        assert list(PROVIDERS) == ["libvirt", "virtualbox", "docker-compose"]
        assert SUPPORTED_PROVIDERS == list(PROVIDERS)
        assert set(PROVIDER_FACTS) == set(PROVIDERS)

    @pytest.mark.parametrize("name", list(PROVIDER_FACTS))
    def test_what_is_true_of_each(self, name):
        scope, unit_key, runtimes, versions, has_defaults = PROVIDER_FACTS[name]
        spec = PROVIDERS[name]
        assert isinstance(spec, ProviderSpec)
        assert spec.scope == scope
        assert spec.unit_key == unit_key
        assert spec.runtimes == runtimes
        assert spec.config_versions == versions
        assert (spec.app_defaults is not None) is has_defaults
        assert callable(spec.factory)

    @pytest.mark.parametrize("name", list(PROVIDER_FACTS))
    def test_a_spec_is_not_to_be_changed_in_place(self, name):
        with pytest.raises(dataclasses.FrozenInstanceError):
            PROVIDERS[name].scope = "cluster"
        with pytest.raises(AttributeError):
            PROVIDERS[name].runtimes.add("docker-compose")

    @pytest.mark.parametrize("name", list(PROVIDER_FACTS))
    def test_the_runtimes_it_names_are_runtimes_by_their_own_names(self, name):
        """Not by an alias: a caller makes the runtime's name canonical
        before it asks whether a provider takes it."""
        assert PROVIDERS[name].runtimes <= set(RUNTIMES)

    def test_libvirts_app_defaults_are_its_tools_as_found(self, monkeypatch):
        monkeypatch.setattr(
            shutil, "which",
            lambda name, *a, **k: "/usr/bin/virsh" if name == "virsh" else None)
        defaults = PROVIDERS["libvirt"].app_defaults()
        assert defaults == {
            "uri": "qemu:///system",
            "use_sudo": False,
            "verbose": False,
            "virt_install_cmd": "virt-install",
            "virt_clone_cmd": "virt-clone",
            "virt_sysprep_cmd": "virt-sysprep",
            "virt_sysprep_timeout": 300,
            "virsh_cmd": "/usr/bin/virsh",
        }
        # a caller gets a dict of its own
        defaults["uri"] = "changed"
        assert PROVIDERS["libvirt"].app_defaults()["uri"] == "qemu:///system"


class TestProviderSpecLookup:

    @pytest.mark.parametrize("name", list(PROVIDER_FACTS))
    def test_a_registered_name_gives_its_spec(self, name):
        assert provider_spec(name) is PROVIDERS[name]

    @pytest.mark.parametrize("value", [
        "warpdrive", "Libvirt", "", None, 5, ["libvirt"], {"libvirt": {}}],
        ids=["unknown", "other-case", "empty", "None", "int", "list", "dict"])
    def test_anything_else_a_config_may_hold_gives_none(self, value):
        assert provider_spec(value) is None


class TestCreateSession:

    def test_a_name_nothing_registers_is_a_value_error_listing_the_ones_there_are(
            self):
        with pytest.raises(ValueError) as refused:
            create_session("warpdrive", {})
        assert type(refused.value) is ValueError
        assert str(refused.value) == (
            "unknown provider type: 'warpdrive' (supported: docker-compose, "
            "libvirt, virtualbox)")

    def test_the_session_comes_from_the_specs_factory(self, monkeypatch):
        built = []
        spec = dataclasses.replace(
            PROVIDERS["libvirt"],
            factory=lambda config: built.append(config) or "a session")
        monkeypatch.setitem(PROVIDERS, "libvirt", spec)
        assert create_session("libvirt", {"provider": {}}) == "a session"
        assert built == [{"provider": {}}]


# ---------------------------------------------------------------------------
# Runtimes
# ---------------------------------------------------------------------------

class TestRuntimeRegistry:

    def test_the_runtimes_and_the_names_they_can_be_asked_for_by(self):
        assert list(RUNTIMES) == ["local", "docker-compose"]
        assert RUNTIMES["local"].factory is LocalRuntime
        assert RUNTIMES["local"].aliases == ()
        assert RUNTIMES["docker-compose"].factory is DockerComposeRuntime
        assert RUNTIMES["docker-compose"].aliases == ("docker",)
        # aliases first, in the order the unknown-runtime error has always
        # listed them
        assert runtime_names() == ["local", "docker", "docker-compose"]

    @pytest.mark.parametrize("name", ["local", "docker-compose"])
    def test_a_runtime_goes_by_the_name_it_is_registered_under(self, name):
        assert RUNTIMES[name].factory().name == name

    def test_no_alias_is_a_runtimes_own_name_or_given_twice(self):
        aliases = [alias for spec in RUNTIMES.values() for alias in spec.aliases]
        assert len(aliases) == len(set(aliases))
        assert not set(aliases) & set(RUNTIMES)

    def test_the_runtime_used_when_none_is_named(self):
        assert DEFAULT_RUNTIME == "local"
        assert DEFAULT_RUNTIME in RUNTIMES


class TestCanonicalRuntimeName:

    @pytest.mark.parametrize("name, canonical", [
        ("local", "local"),
        ("docker", "docker-compose"),
        ("docker-compose", "docker-compose"),
    ])
    def test_an_alias_gives_the_runtimes_own_name(self, name, canonical):
        assert canonical_runtime_name(name) == canonical

    @pytest.mark.parametrize("name", [
        "remote", "Docker", " docker", "docker ", "", None],
        ids=["unknown", "other-case", "leading-blank", "trailing-blank",
             "empty", "None"])
    def test_anything_else_comes_back_as_it_is(self, name):
        """Names are matched as written, and a name boxman does not know is
        not taken for one it does."""
        assert canonical_runtime_name(name) == name


class TestCreateRuntime:

    @pytest.mark.parametrize("name, runtime", [
        ("local", LocalRuntime), ("docker", DockerComposeRuntime),
        ("docker-compose", DockerComposeRuntime)])
    def test_every_name_gives_its_runtime_with_the_config_it_was_given(
            self, name, runtime):
        built = create_runtime(name, config={"ready_timeout": 7})
        assert type(built) is runtime
        assert built.config == {"ready_timeout": 7}

    @pytest.mark.parametrize("name", ["aws-magic", "Docker", "", None],
                             ids=["unknown", "other-case", "empty", "None"])
    def test_any_other_name_is_a_config_error_listing_the_names_there_are(
            self, name):
        with pytest.raises(ConfigError) as refused:
            create_runtime(name)
        assert str(refused.value) == (
            f"unknown runtime '{name}', supported: local, docker, "
            f"docker-compose")
