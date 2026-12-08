"""
The guard that refuses a provider under a runtime it does not run under.

Which runtimes a provider runs under is in its spec; the guard reads that
and says, in the provider's own wording, what to change. What it leads to
at the command line (exit 2, and when) is in
``test_provider_runtime_pairs.py``.
"""

from __future__ import annotations

import dataclasses

import pytest

from boxman.exceptions import ConfigError
from boxman.providers import PROVIDERS
from boxman.scripts.app import (
    ensure_provider_runs_under,
    ensure_virtualbox_runtime_is_local,
)

COMPOSE = (
    "the docker-compose provider requires runtime 'local' (got '{runtime}'). "
    "The 'docker-compose' runtime is libvirt-in-a-container — a different "
    "setting; see doc/docker-compose-provider/config-schema.md.")
VIRTUALBOX = (
    "the 'virtualbox' provider only supports the 'local' runtime, but the "
    "resolved runtime is '{runtime}'. Remove the --runtime flag / the "
    "'runtime:' setting in boxman.yml, or set it to 'local'.")


def _refusal(provider: str, runtime: str) -> str:
    with pytest.raises(ConfigError) as refused:
        ensure_provider_runs_under(provider, runtime)
    return str(refused.value)


class TestWhatIsAccepted:

    @pytest.mark.parametrize("provider", list(PROVIDERS))
    def test_every_provider_runs_locally(self, provider):
        ensure_provider_runs_under(provider, "local")

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose"])
    def test_libvirt_runs_under_the_docker_runtime_however_it_is_spelled(
            self, runtime):
        ensure_provider_runs_under("libvirt", runtime)

    @pytest.mark.parametrize("runtime", ["local", "docker", "remote"])
    def test_a_provider_nothing_registers_is_not_this_guards_to_refuse(
            self, runtime):
        """Building its session refuses it, naming the providers there are."""
        ensure_provider_runs_under("warpdrive", runtime)


class TestWhatIsRefused:

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose", "remote"])
    def test_the_compose_provider_in_its_own_words(self, runtime):
        assert _refusal("docker-compose", runtime) == COMPOSE.format(
            runtime=runtime)

    @pytest.mark.parametrize("runtime", ["docker", "docker-compose", "remote"])
    def test_virtualbox_in_its_own_words(self, runtime):
        assert _refusal("virtualbox", runtime) == VIRTUALBOX.format(
            runtime=runtime)
        with pytest.raises(ConfigError) as refused:
            ensure_virtualbox_runtime_is_local(runtime)
        assert str(refused.value) == VIRTUALBOX.format(runtime=runtime)

    def test_the_runtime_is_named_as_it_was_given_braces_and_all(self):
        assert _refusal("virtualbox", "{docker}") == VIRTUALBOX.format(
            runtime="{docker}")

    def test_a_provider_with_no_wording_of_its_own_says_what_it_runs_under(self):
        """libvirt has none: every runtime boxman has takes it. A name
        boxman does not know never reaches the guard from the command line."""
        assert _refusal("libvirt", "remote") == (
            "the 'libvirt' provider does not run under the 'remote' runtime "
            "(it runs under: docker-compose, local).")


class TestItReadsTheSpec:
    """Not the provider's name: change what a spec says, and the guard
    follows."""

    @staticmethod
    def _with_runtimes(monkeypatch, provider, *runtimes):
        monkeypatch.setitem(PROVIDERS, provider, dataclasses.replace(
            PROVIDERS[provider], runtimes=frozenset(runtimes)))

    @pytest.mark.parametrize("provider", ["docker-compose", "virtualbox"])
    def test_a_provider_given_the_docker_runtime_is_let_through(
            self, monkeypatch, provider):
        self._with_runtimes(monkeypatch, provider, "local", "docker-compose")
        ensure_provider_runs_under(provider, "docker")
        ensure_provider_runs_under(provider, "docker-compose")

    def test_a_provider_that_loses_a_runtime_is_refused_under_it(
            self, monkeypatch):
        self._with_runtimes(monkeypatch, "libvirt", "local")
        ensure_provider_runs_under("libvirt", "local")
        assert _refusal("libvirt", "docker") == (
            "the 'libvirt' provider does not run under the 'docker' runtime "
            "(it runs under: local).")

    def test_a_provider_with_no_runtime_at_all_is_refused_everywhere(
            self, monkeypatch):
        self._with_runtimes(monkeypatch, "virtualbox")
        assert _refusal("virtualbox", "local") == VIRTUALBOX.format(
            runtime="local")
