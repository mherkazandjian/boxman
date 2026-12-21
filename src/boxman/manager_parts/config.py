"""Config loading, schema versioning, and inventory rendering for BoxmanManager."""





import json
import os
import re
from typing import Any

import jinja2
import yaml

from boxman.exceptions import ConfigError
from boxman.providers import PROVIDERS, primary_provider_type, provider_spec
from boxman.utils.config_diagnostics import (
    template_config_error,
    yaml_config_error,
)
from boxman.utils.jinja_env import create_jinja_env


class ConfigMixin:

    def load_app_config(self, config: dict[str, Any]) -> None:
        """
        Load the boxman application-level configuration (from boxman.yml).

        Args:
            config: The parsed boxman.yml configuration dictionary
        """
        self.app_config = config

    def load_config(self, config_path: str) -> dict[str, Any]:
        """
        Load configuration from a YAML file.

        The file is first treated as a Jinja template and rendered,
        then parsed as YAML.

        Args:
            config_path: Path to the configuration file

        Returns:
            Dict containing the configuration

        Raises:
            ConfigError: If the configuration file does not exist.
        """
        # get the directory and filename for jinja template loading
        config_dir = os.path.dirname(os.path.abspath(config_path))
        config_filename = os.path.basename(config_path)

        # expose the config file location as env vars so templates can use
        # {{ env("BOXMAN_CONF_FILE") }} and {{ env("BOXMAN_CONF_DIR") }}: the
        # conf being loaded, unless the user set one, which stays. What
        # boxman set is kept beside it (BOXMAN_OWN_*), so that a later load
        # -- in this process, or in a boxman a task or a hook starts, which
        # inherits both -- tells boxman's value from the user's and replaces it.
        for name, value in (('BOXMAN_CONF_FILE', os.path.abspath(config_path)),
                            ('BOXMAN_CONF_DIR', config_dir)):
            own = name.replace('BOXMAN_', 'BOXMAN_OWN_', 1)
            if os.environ.get(name) in (None, os.environ.get(own)):
                os.environ[name] = os.environ[own] = value

        # create jinja environment with boxman helpers (env(), env_required(), etc.)
        env = create_jinja_env(config_dir)

        # Read raw content and convert bare {{ name }} placeholders to
        # {name} markers before Jinja2 rendering.  Bare names (no parens,
        # dots, pipes, etc.) are task-command placeholders, not real Jinja2
        # expressions — real ones are function calls like {{ env("VAR") }}.
        #
        # IMPORTANT: variables defined by Jinja2 control flow ({% for %},
        # {% set %}) must be excluded from this substitution so that Jinja2
        # can render them correctly.  Without this exclusion, a loop like
        #   {% for suffix in 'abc' %} ... disk{{ suffix }} ... {% endfor %}
        # would have {{ suffix }} converted to {suffix} before Jinja2 runs,
        # leaving the literal string "disk{suffix}" in the output.
        raw_path = os.path.join(config_dir, config_filename)
        try:
            with open(raw_path) as fobj:
                raw_content = fobj.read()
        except FileNotFoundError as exc:
            raise ConfigError(
                f"project config not found: {raw_path}") from exc

        # collect all variable names introduced by jinja2 control flow
        jinja_ctrl_vars: set = set()
        jinja_ctrl_vars.update(re.findall(r'\{%-?\s*for\s+(\w+)\s+in\b', raw_content))
        jinja_ctrl_vars.update(re.findall(r'\{%-?\s*set\s+(\w+)\s*=', raw_content))

        def _preserve_jinja_vars(m: re.Match) -> str:
            name = m.group(1)
            if name in jinja_ctrl_vars:
                return m.group(0)   # keep {{ name }} for Jinja2 to render
            return '{' + name + '}'  # task placeholder → {name}

        preserved = re.sub(r"\{\{\s*(\w+)\s*\}\}", _preserve_jinja_vars, raw_content)

        # load and render the template from the pre-processed string.
        # NOTE: pass os.environ as 'environ' (not 'env') to avoid shadowing
        # the env() helper function registered in the Jinja globals.
        try:
            template = env.from_string(preserved)
            rendered_yaml = template.render(
                environ=os.environ,
            )
        except ConfigError:
            # env_required() already raises a typed error of its own, with
            # a message naming the variable. Don't bury it.
            raise
        except jinja2.TemplateError as exc:
            raise template_config_error(exc, raw_path) from exc

        # Dump the rendered YAML *before* parsing it, so a parse failure can
        # point at the artifact whose line numbers the error refers to.
        # The dump is a debugging aid: a read-only config dir, an `ro`
        # worktree or a full disk must not fail the command (#164 CL-C1).
        rendered_filename = f"{os.path.splitext(config_filename)[0]}.rendered.yml"
        rendered_path = os.path.join(config_dir, rendered_filename)
        try:
            # 0600 from the moment it exists: every env() is resolved in here,
            # and the shipped boxes render `admin_pass: {{ env(...) }}` into
            # it. O_CREAT's mode only applies to a file being created, so an
            # already-existing one -- written 0644 by an older boxman -- is
            # tightened explicitly rather than left as it was found.
            fd = os.open(rendered_path,
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as fobj:
                # before the first byte, not after the last: O_CREAT's mode
                # applies only to a file being created, so an existing 0644
                # one -- written by an older boxman -- would otherwise hold
                # freshly rendered credentials at 0644 for the length of the
                # write, and keep them there entirely if the write failed
                os.fchmod(fobj.fileno(), 0o600)
                fobj.write(rendered_yaml)
        except OSError as exc:
            self.logger.warning(
                f"could not write the rendered config to {rendered_path} "
                f"({exc.strerror or exc}); continuing without it")
            rendered_path = None
        else:
            self.logger.info(f"rendered YAML template written to {rendered_path}")

        # Keep the rendered text in memory: `boxman conf` reads it back to
        # show the effective config, and the dump above may not exist.
        self.rendered_config_text = rendered_yaml

        # parse the rendered yaml
        try:
            conf = yaml.safe_load(rendered_yaml)
        except yaml.YAMLError as exc:
            raise yaml_config_error(exc, raw_path, rendered_path) from exc

        # apply schema-version handling (v2.0 boxes:→vms: normalization etc.)
        # before returning, so every downstream consumer sees the internal
        # (v1.0-shaped) config regardless of the on-disk schema version.
        conf = self._apply_config_version(conf)
        # for every verb, before anything runs: a network's name is a string
        self._check_network_keys(conf)

        return conf

    def _apply_config_version(self, conf: dict[str, Any] | None) -> dict[str, Any] | None:
        """
        Dispatch on the config's ``version:`` key and return the config in
        boxman's internal (v1.0) shape.

        - No ``version:`` key, ``'1.0'`` (or the unquoted YAML numeric
          ``1`` / ``1.0``) → returned unchanged (v1.0 is supported
          indefinitely and stays byte-identical).
        - ``'2.0'`` (or unquoted ``2`` / ``2.0``) → :meth:`normalize_v2_config`
          (per-cluster ``boxes:``→``vms:`` for libvirt clusters, schema
          validation).
        - anything else → :class:`~boxman.exceptions.ConfigError`.

        Whatever the version, a ``clusters:``, ``vms:`` or ``boxes:`` block
        that rendered empty is then normalised from ``None`` to ``{}`` by
        :meth:`_normalize_empty_blocks`.

        The value is compared as a string so unquoted YAML numerics work:
        ``version: 2`` and ``version: 2.0`` both select v2.0. Quoting
        (``version: '2.0'``) is still recommended — see
        ``doc/docker-compose-provider/config-schema.md``.

        Args:
            conf: The parsed project configuration. A non-mapping root
                (``None``, list, scalar — e.g. an empty file) is returned
                unchanged rather than raising, so malformed input surfaces
                later through the normal path, not as an ``AttributeError``
                here.

        Returns:
            The version-normalized configuration.

        Raises:
            ConfigError: If ``version:`` is set to an unsupported value.
        """
        if not isinstance(conf, dict):
            return conf

        version = str(conf.get('version', '1.0')).strip()
        if version in ('1', '1.0'):
            self._reject_v1_docker_compose(conf)
            self._warn_on_v1_boxes(conf)
        elif version in ('2', '2.0'):
            conf = self.normalize_v2_config(conf)
        else:
            raise ConfigError(
                f"unsupported config version: '{version}' "
                f"(supported: '1.0', '2.0')"
            )

        return self._normalize_empty_blocks(conf)

    @staticmethod
    def _normalize_empty_blocks(conf: dict[str, Any]) -> dict[str, Any]:
        """
        Turn a block that rendered empty into the empty mapping its readers
        expect.

        ``clusters:``, ``vms:`` or ``boxes:`` followed by nothing parses as
        ``None`` — the natural output of a Jinja loop that selected no entry,
        such as a per-site ``vms:`` block on the site that owns no VM. Every
        downstream reader iterates these as mappings, so the ``None`` surfaced
        as an ``AttributeError`` traceback from ``boxman ps`` (and any other
        verb) instead of "nothing defined". Only a *present* empty block is
        normalised; an absent key stays absent, so "no such block" keeps its
        meaning for the readers that test for it.

        An empty ``workspace:`` is no workspace: it is taken out, so every
        reader sees what it sees with the key absent (``workspace.get(...)``
        on ``None`` was an ``AttributeError`` traceback at load).
        """
        if 'workspace' in conf and conf['workspace'] is None:
            del conf['workspace']
        if 'clusters' in conf and conf['clusters'] is None:
            conf['clusters'] = {}
        for cluster in (conf.get('clusters') or {}).values():
            if not isinstance(cluster, dict):
                continue
            for key in ('vms', 'boxes'):
                if key in cluster and cluster[key] is None:
                    cluster[key] = {}
        return conf

    def _reject_v1_docker_compose(self, conf: dict[str, Any]) -> None:
        """
        Reject a v1.0 / versionless config that resolves any cluster to a
        provider not wired for version 1.0: the docker-compose provider.

        Which versions a provider is wired for is in its spec
        (:attr:`~boxman.providers.ProviderSpec.config_versions`).
        The docker-compose provider consumes ``boxes:``, which v1.0 ignores
        (see :meth:`_warn_on_v1_boxes`). Without this guard the cluster would
        be picked up by ``_compose_clusters`` and provisioned into live
        services *despite* the v1 nudge telling the user those boxes are
        ignored — the warning and the behaviour would contradict. The
        provider is new in this epic, so no legitimate v1 config uses it;
        failing fast with a clear message is safe.

        A provider the registry does not know is not looked at here, as
        before: building its session refuses it.

        Raises:
            ConfigError: If a cluster's effective provider (per-cluster
                ``provider:`` or the primary provider) is not wired for
                version 1.0.
        """
        for cluster_name, cluster in (conf.get('clusters') or {}).items():
            if not isinstance(cluster, dict):
                continue
            provider = cluster.get('provider') or primary_provider_type(conf)
            spec = provider_spec(provider)
            if spec is not None and '1.0' not in spec.config_versions:
                raise ConfigError(
                    f"cluster '{cluster_name}' uses the {provider} "
                    f"provider, which requires version: '2.0' ({provider} "
                    f"clusters consume '{spec.unit_key}:', ignored under v1.0). Add "
                    f"\"version: '2.0'\" to the config."
                )

    def _warn_on_v1_boxes(self, conf: dict[str, Any]) -> None:
        """
        Warn when a v1.0 config uses the v2.0-only ``boxes:`` key.

        In v1.0 nothing reads ``boxes:``, so such boxes are silently
        ignored — including in a partial migration where a cluster carries
        both ``vms:`` (provisioned) and ``boxes:`` (dropped). The warning
        fires whenever ``boxes:`` is present, regardless of ``vms:``. It is
        a log-only nudge toward ``version: '2.0'`` and does not change v1.0
        provisioning behaviour.
        """
        for cluster_name, cluster in (conf.get('clusters') or {}).items():
            if isinstance(cluster, dict) and 'boxes' in cluster:
                self.logger.warning(
                    f"cluster '{cluster_name}' uses 'boxes:' but the config "
                    f"is v1.0 — 'boxes:' is only recognised under "
                    f"version: '2.0', so these boxes are ignored. Add "
                    f"\"version: '2.0'\" or rename 'boxes:' to 'vms:'."
                )

    def normalize_v2_config(self, conf: dict[str, Any]) -> dict[str, Any]:
        """
        Normalize a v2.0 config into boxman's internal (v1.0) shape.

        For each cluster the effective provider is
        ``cluster.get('provider') or primary_provider_type(conf)`` (the
        same resolution :meth:`provider_type_for_cluster` uses). Then, per
        the design compatibility matrix:

        - **libvirt** clusters: ``boxes:`` is renamed to ``vms:`` so the
          ~35 existing libvirt call sites are untouched; a cluster still
          using ``vms:`` is accepted with a deprecation warning; declaring
          both ``boxes:`` and ``vms:`` is ambiguous and rejected.
        - **docker-compose** clusters: ``boxes:`` is kept as-is (consumed
          by the Phase 3 ``DockerComposeSession``); ``vms:`` is rejected.
        - any **other** provider (the legacy ``virtualbox``, or an unknown
          value / typo) is rejected — v2.0 supports only ``libvirt`` and
          ``docker-compose`` today, and silently leaving ``boxes:``
          untouched would provision an empty cluster.

        A per-box ``provider:`` key is a config error (ADR-001): providers
        are declared at the cluster level only.

        The config is **mutated in place** and also returned; it is meant
        to run once over a freshly parsed config (``load_config`` re-parses
        each call). Re-running over an already-normalized dict — whose
        ``boxes:`` were popped but whose ``version:`` stays ``'2.0'`` —
        would treat the renamed ``vms:`` as a legacy key and emit a
        spurious deprecation warning.

        Args:
            conf: The parsed v2.0 project configuration.

        Returns:
            The normalized configuration (same object).

        Raises:
            ConfigError: On an ambiguous, provider-incompatible, or
                unknown-provider cluster, or a per-box ``provider:``.
        """
        for cluster_name, cluster in (conf.get('clusters') or {}).items():
            if not isinstance(cluster, dict):
                continue

            provider = cluster.get('provider') or primary_provider_type(conf)
            has_boxes = 'boxes' in cluster
            has_vms = 'vms' in cluster

            # ADR-001: a `provider:` on an individual box is a config error;
            # inspect both the boxes: mapping and the legacy vms: mapping.
            self._reject_per_box_provider(cluster_name, cluster.get('boxes'))
            self._reject_per_box_provider(cluster_name, cluster.get('vms'))

            # what the provider's units are under (``vms:`` for libvirt,
            # ``boxes:`` for docker-compose) decides what is done with the
            # generic ``boxes:`` key; a provider not wired for 2.0
            # (virtualbox) or not registered falls through to a refusal
            spec = provider_spec(provider)
            wired = spec is not None and '2.0' in spec.config_versions

            if wired and spec.unit_key == 'vms':
                if has_boxes and has_vms:
                    raise ConfigError(
                        f"cluster '{cluster_name}' declares both 'boxes:' "
                        f"and 'vms:' — use one (prefer 'boxes:' in v2.0)."
                    )
                if has_boxes:
                    cluster['vms'] = cluster.pop('boxes')
                elif has_vms:
                    self.logger.warning(
                        f"cluster '{cluster_name}' uses the legacy 'vms:' "
                        f"key under version: '2.0' — 'boxes:' is the "
                        f"preferred generic key. 'vms:' remains accepted."
                    )
            elif wired:
                if has_vms:
                    raise ConfigError(
                        f"cluster '{cluster_name}' declares 'vms:'; "
                        f"{provider} clusters only support '{spec.unit_key}:'."
                    )
                # 'boxes:' is kept verbatim for the docker-compose provider.
            elif provider in PROVIDERS:
                # a registered provider not yet wired for v2.0 (virtualbox)
                raise ConfigError(
                    f"cluster '{cluster_name}': provider '{provider}' is "
                    f"not supported under config version '2.0' yet — use "
                    f"version: '1.0' with 'vms:' for '{provider}' clusters."
                )
            else:
                raise ConfigError(
                    f"cluster '{cluster_name}': unknown provider "
                    f"'{provider}' (known: {', '.join(sorted(PROVIDERS))})."
                )

        return conf

    @staticmethod
    def _reject_per_box_provider(cluster_name: str, boxes: Any) -> None:
        """
        Raise if any box in *boxes* declares a ``provider:`` key.

        ADR-001 assigns per-box-provider validation to Phase 2: a provider
        is a cluster-level concern, so a ``provider:`` inside an individual
        box (which ``provider_type_for_cluster`` would silently ignore) is
        rejected rather than accepted and dropped.
        """
        for box_name, box in (boxes or {}).items():
            if isinstance(box, dict) and 'provider' in box:
                raise ConfigError(
                    f"box '{box_name}' in cluster '{cluster_name}' declares "
                    f"a 'provider:' key — per-box providers are not "
                    f"supported (ADR-001); declare 'provider:' on the "
                    f"cluster instead."
                )

    @staticmethod
    def _check_network_keys(conf: Any) -> None:
        """
        A cluster's ``networks:`` and the top-level ``shared_networks:`` are
        keyed by each network's name, a string; YAML reads ``1:``, ``1.5:``,
        ``yes:`` or ``null:`` as no string. Named so in a cluster, a network
        ended ``up`` and ``update`` in an ``AttributeError`` traceback (a
        first ``up`` once the project was registered and its templates
        built), and stopped ``deprovision`` and ``destroy`` at their
        networks. A shared network's bridge was made, but nothing could
        attach to it by that name: an adapter's ``network_source`` is a
        string. Every cluster's, whatever its provider: a docker-compose
        cluster's network so named was written to its compose file, where
        no box could name it.

        A block that is no mapping is left to its readers.

        Raises:
            ConfigError: naming the block by its path, and the key.
        """
        if not isinstance(conf, dict):
            return
        clusters = conf.get('clusters')
        blocks = [('shared_networks', conf.get('shared_networks'))] + [
            (f'clusters.{name}.networks', cluster.get('networks'))
            for name, cluster in (clusters.items()
                                  if isinstance(clusters, dict) else ())
            if isinstance(cluster, dict)]
        for where, networks in blocks:
            for key in networks if isinstance(networks, dict) else ():
                if isinstance(key, str):
                    continue
                what = ('nothing (null)' if key is None
                        else f"a boolean ({str(key).lower()})"
                        if isinstance(key, bool)
                        else f"a number ({key})" if isinstance(key, int | float)
                        else f"a {type(key).__name__} ({key})")
                raise ConfigError(
                    f"{where} has a key that is {what}; a network's name "
                    f"must be a string: put it in quotes")

    @staticmethod
    def _render_inventory(host_aliases, cluster_groups, host_extra_vars=None) -> str:
        """
        Render an Ansible ``01-hosts.yml`` body.

        Args:
            host_aliases: iterable of ``(host_key, boxman_alias)`` placed under
                ``all.hosts``.
            cluster_groups: mapping of group name → list of host keys, rendered
                as ``all.children.<group>.hosts``.
            host_extra_vars: optional ``{host_key: {var: value}}`` of extra host
                vars (e.g. ``ansible_connection``/``ansible_host`` for
                docker-compose containers reached via ``community.docker``).
                VM hosts pass nothing and render exactly as before.

        Returns:
            The YAML text (identical in shape to what boxman has always
            generated for the combined workspace inventory).
        """
        host_extra_vars = host_extra_vars or {}
        host_blocks: list[str] = []
        for host, alias in host_aliases:
            lines = [f'        {host}:', f'          boxman_alias: "{alias}"']
            for var, value in (host_extra_vars.get(host) or {}).items():
                # a bool unquoted: ansible coerces "False" for a typed option,
                # but `ansible_host_key_checking` is read with `is False` once
                # coerced, and an untyped consumer would see a truthy string.
                # Anything else as a JSON string, which is a YAML
                # double-quoted scalar: a VM's ansible_host comes from its
                # hostname:, which nothing has checked yet (#247)
                rendered = ('true' if value is True else 'false'
                            if value is False else json.dumps(str(value), ensure_ascii=False))
                lines.append(f'          {var}: {rendered}')
            host_blocks.append('\n'.join(lines))
        host_lines = '\n'.join(host_blocks)
        children_lines: list[str] = []
        for group, hosts in cluster_groups.items():
            children_lines.append(f'    {group}:')
            children_lines.append('      hosts:')
            for host in hosts:
                children_lines.append(f'        {host}:')
        children_section = '\n'.join(children_lines)
        return (
            f"---\n"
            f"all:\n"
            f"  hosts:\n"
            f"{host_lines}\n"
            f"  children:\n"
            f"{children_section}\n"
        )

    @staticmethod
    def _cluster_inventory_key(cluster: dict) -> str:
        """
        Resolve the ``files`` key for a cluster's own ``01-hosts.yml``.

        Honors a per-cluster ``inventory:`` override (relative to the cluster
        workdir, or absolute); otherwise defaults to ``inventory/01-hosts.yml``
        under the cluster workdir. The key is consumed by ``provision_files``,
        which writes cluster files with ``rootdir=cluster['workdir']`` — so an
        absolute override naturally bypasses the workdir, mirroring how the
        workspace-level custom inventory path is handled.
        """
        inv = cluster.get('inventory')
        if inv:
            inv = os.path.normpath(os.path.expanduser(str(inv)))
            return os.path.join(inv, '01-hosts.yml')
        return os.path.join('inventory', '01-hosts.yml')
