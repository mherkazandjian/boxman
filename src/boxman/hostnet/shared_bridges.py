"""Host-level Linux bridge management for shared L2 domains.

A ``shared_networks:`` entry in ``conf.yml`` maps to a plain Linux
bridge on the host. Both sides of a hybrid topology attach to the same
bridge:

- boxman libvirt VMs via ``<interface type='bridge'><source bridge='X'/>``.
- External lab tools (a containerlab ``kind: bridge`` node named like
  the bridge, EVE-NG pnet, GNS3 cloud) via their own veth plumbing.
  Not containerlab's ``host:<name>`` endpoint: that creates a host
  interface by that name, and collides with the bridge.

The resulting L2 domain lets a boxman VM and an emulated switch trade
LLDP/DHCP/802.1Q/STP as if they were cabled into the same physical
switch.

This module is intentionally small: create-if-missing, bring up, set
a couple of sysfs knobs. No teardown — shared bridges can be referenced
by multiple boxman projects concurrently, so removing them is an
explicit user action, not a side effect of ``boxman destroy``.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import invoke

from boxman import log
from boxman.exceptions import ConfigError, NetworkError
from boxman.utils.shell import run

#: Valid Linux bridge names: shell-safe characters only, and at most 15
#: chars — the kernel's IFNAMSIZ is 16 bytes *including* the trailing NUL.
BRIDGE_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")

#: The keys a ``shared_networks:`` entry takes, those its readers read: the
#: bridge's own (:func:`ensure`), then a docker-compose box's macvlan network
#: on it (``ComposeGenerator._shared_macvlan_networks()``). Nothing else
#: reads an entry: containerlab names the bridge in its own topology. A key
#: a reader starts to read goes here, or :func:`validate` refuses it.
ENTRY_KEYS = ("bridge", "mtu", "stp", "disable_netfilter",
              "subnet", "gateway", "ip_range", "compose_extra")

#: The least ``mtu`` a Linux bridge takes: ``ETH_MIN_MTU`` of
#: ``linux/if_ether.h`` (68, RFC 791's least IPv4 MTU), the ``min_mtu`` of
#: an Ethernet device, a bridge among them (``ip -d link``: ``minmtu 68``).
BRIDGE_MIN_MTU = 68
#: The most: ``ETH_MAX_MTU`` (65535, ``IP_MAX_MTU``, the most an IPv4
#: header's total length holds), the ``max_mtu`` the kernel gives a bridge
#: (``maxmtu 65535``).
BRIDGE_MAX_MTU = 65535

#: The host-wide switch ``disable_netfilter`` turns off; there while
#: br_netfilter is loaded, and any user may read it.
NF_CALL_IPTABLES = Path("/proc/sys/net/bridge/bridge-nf-call-iptables")


def _validate_bridge_name(name: Any, entry_name: str) -> None:
    """Raise :class:`ConfigError` unless *name* is a usable bridge name.

    Bridge names are interpolated into sudo'd shell commands and must
    fit the kernel's IFNAMSIZ 15-character limit, so reject anything
    outside ``^[a-zA-Z0-9_.-]{1,15}$`` up front. A name YAML reads as no
    string (``1234``, ``yes``) ended in a ``TypeError`` traceback here.
    """
    if not isinstance(name, str):
        kind = ('a boolean' if isinstance(name, bool)
                else 'a number' if isinstance(name, int | float)
                else f'a {type(name).__name__}')
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: invalid bridge name {name!r}: "
            f"it is {kind}, not a string: put it in quotes")
    if not BRIDGE_NAME_RE.fullmatch(name):
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: invalid bridge name {name!r}: "
            f"must match {BRIDGE_NAME_RE.pattern} "
            f"(kernel IFNAMSIZ 15-char limit)"
        )


def _normalise_bool(value: Any, entry_name: str, key: str) -> bool:
    """Coerce a configured on/off value to a bool.

    Same accepted spellings as a libvirt network's ``bridge.stp`` (see
    ``Network._normalise_stp``): yaml reads an unquoted ``on`` as the boolean
    True, while a quoted ``"off"`` arrives as a string. Plain truthiness is
    wrong for the latter -- a non-empty ``"off"`` is truthy, so it would turn
    the setting *on*, which for ``disable_netfilter`` means silently weakening
    bridge filtering host-wide. Anything that is neither on nor off is
    rejected rather than quietly becoming ``off``.
    """
    # A fast path only: str(True).lower() is "true" and str(False).lower() is
    # "false", both of which the tables below already accept, so removing this
    # changes nothing observable. Noted because a branch-guard mutation sweep
    # reports it as a survivor, and it is an equivalent mutant rather than a
    # gap in the tests -- no test can kill it.
    if isinstance(value, bool):
        return value

    text = str(value).strip().lower()
    if text in ('on', 'true', 'yes', '1'):
        return True
    if text in ('off', 'false', 'no', '0'):
        return False
    raise ConfigError(
        f"shared_networks[{entry_name!r}]: {key!r} must be on or off, "
        f"got {value!r}"
    )


def _needs_sudo() -> bool:
    """Whether the privileged bridge commands have to go through ``sudo``.

    Creating a bridge, ``ip link set``, the ``iptables`` accept rules and the
    ``bridge-nf-call-iptables`` sysctl all require CAP_NET_ADMIN — in practice,
    root. **No group membership grants it.** That is the whole point of
    deciding it here rather than taking it from the caller: a user in the
    ``libvirt`` group, for whom ``provider.libvirt.use_sudo: false`` is the
    *correct* setting because virsh genuinely needs no sudo for them, still
    gets ``RTNETLINK answers: Operation not permitted`` from ``ip link add``.
    The two settings share a word and mean different things, and threading the
    provider's flag in here (#164 FBN-12) broke every project that set it —
    bridges could no longer be brought up at all.

    So this is not a configuration question but a fact about the process:
    prefix ``sudo`` unless we are already root. When we are root the prefix is
    not merely redundant, it is a liability — ``sudo`` is frequently absent
    from a container image, which is the case FBN-12 was actually right about.

    Two things this does not detect, both failing loudly on the first command
    rather than being guessed at:

    - a *non-root* process that holds CAP_NET_ADMIN directly (``setcap
      cap_net_admin+ep`` on ``ip``, or a container granted the capability) does
      not need sudo, but still gets the prefix.
    - a *root* process whose bounding set excludes CAP_NET_ADMIN (a container
      without ``--cap-add=NET_ADMIN``) is refused anyway, and no prefix would
      help: sudo cannot grant a capability the bounding set excludes.
    """
    return os.geteuid() != 0


def _sudo_prefix(needs_sudo: bool) -> str:
    """``"sudo "`` when the process is not already root, else nothing."""
    return "sudo " if needs_sudo else ""


def _bridge_exists(name: str) -> bool:
    """Whether *name* exists as a link on the host.

    Deliberately not sudo'd: ``ip link show`` reads netlink, which is
    world-readable, so requiring root here would break a host that runs
    boxman unprivileged for read-only work. ``iptables -L`` below is the
    probe that genuinely needs it.
    """
    result = run(f"ip link show dev {shlex.quote(name)}", warn=True, hide=True)
    return result.ok


@contextlib.contextmanager
def _host_refusal(what: str) -> Iterator[None]:
    """
    Say a command of the block the host refuses in one line: *what* boxman
    could not do, the command, and what it printed. No CAP_NET_ADMIN, a
    ``sudo`` that wants a password, a link of that name that is no bridge:
    only the host can tell, so :func:`validate` cannot, and each ended in an
    ``UnexpectedExit`` traceback.

    Raises:
        NetworkError: from the command's own error.
    """
    try:
        yield
    except invoke.exceptions.UnexpectedExit as exc:
        result = exc.result
        said = "; ".join(line.strip() for line in (result.stderr or "").splitlines()
                         if line.strip())
        raise NetworkError(
            f"{what}: `{result.command}` exited {result.exited}: "
            f"{said or 'no error output'}") from exc


def _run_sudo(cmd: str, needs_sudo: bool = True) -> None:
    """Run a root-required command, raising on failure."""
    run(f"{_sudo_prefix(needs_sudo)}{cmd}", hide=True)


def _set_sysfs(path: str, value: str, needs_sudo: bool = True) -> None:
    """Write *value* to *path* under sysfs / procfs via ``tee``."""
    run(f"echo {value} | {_sudo_prefix(needs_sudo)}tee {path}", hide=True)


def _scoped_rule_body(bridge: str) -> str:
    """The physdev accept rule body shared by ``-C`` (check) and ``-I`` (insert).

    ``-i <br> -o <br> -m physdev --physdev-is-bridged`` matches frames the
    bridge **forwards between two of its ports** (br_netfilter's FORWARD
    traversal) — e.g. VM↔VM or VM↔containerlab-veth L2 lab traffic on the
    shared bridge — so it isn't dropped by a docker-style
    ``FORWARD``/``DOCKER-USER`` DROP policy while the host keeps
    ``bridge-nf-call-iptables=1`` (decision D8). It is also installed as
    belt-and-braces for macvlan-attached containers, though a macvlan endpoint
    is a child of the bridge *device* rather than a bridge port, so on mainline
    kernels VM↔container frames use the bridge local pass-up / ``br_dev_xmit``
    paths and likely do not traverse filter ``FORWARD`` at all.
    """
    return (f"-i {shlex.quote(bridge)} -o {shlex.quote(bridge)} "
            f"-m physdev --physdev-is-bridged -j ACCEPT")


def _iptables_chain_exists(chain: str, needs_sudo: bool = True) -> bool:
    return run(f"{_sudo_prefix(needs_sudo)}iptables -t filter -n -L {chain}",
               warn=True, hide=True).ok


def _ensure_iptables_rule(chain: str, body: str, needs_sudo: bool = True) -> None:
    """Idempotently insert ``body`` at the top of filter table *chain*.

    Uses ``-C`` (check) before ``-I`` (insert at position 1) so repeated
    ``ensure()`` calls don't stack duplicate rules (spike scenario 7).
    """
    if run(f"{_sudo_prefix(needs_sudo)}iptables -t filter -C {chain} {body}",
           warn=True, hide=True).ok:
        return  # already present
    _run_sudo(f"iptables -t filter -I {chain} 1 {body}", needs_sudo=needs_sudo)


def _ensure_scoped_accept(bridge: str, needs_sudo: bool = True) -> None:
    """Allow bridged lab frames on *bridge* via scoped per-bridge rules (D8).

    Inserts into ``FORWARD`` (works without docker) and, when the
    ``DOCKER-USER`` chain exists (docker host), there too — that copy survives
    a docker daemon restart (docker recreates but does not flush DOCKER-USER),
    which the spike confirmed.

    Known gap: only the IPv4 ``iptables`` filter table is covered. Hosts
    with a restrictive *IPv6* FORWARD policy need the analogous
    ``ip6tables`` accept rule, which is not installed yet — IPv6 lab frames
    forwarded between bridge ports may be dropped on such hosts.
    """
    body = _scoped_rule_body(bridge)
    _ensure_iptables_rule("FORWARD", body, needs_sudo=needs_sudo)
    if _iptables_chain_exists("DOCKER-USER", needs_sudo=needs_sudo):
        _ensure_iptables_rule("DOCKER-USER", body, needs_sudo=needs_sudo)


class _Settings(NamedTuple):
    """What an entry asks of its bridge. None is a key it does not have: it
    has no opinion on it."""
    entry: str
    bridge: str
    mtu: int | None
    stp: bool | None
    disable_netfilter: bool | None


def _settings(entry_name: str, entry: dict[str, Any]) -> _Settings:
    """What the entry *entry_name* asks of its bridge, read and checked from
    the config alone. A key outside :data:`ENTRY_KEYS` is refused.

    Raises:
        ConfigError: naming the entry and the key or the value.
    """
    bridge = entry.get("bridge")
    # Before the bridge is looked for, so a misspelt ``brdige:`` is named.
    # Read by nothing, an ``stpp: on`` left STP as it was, and said nothing.
    unknown = [key for key in entry if key not in ENTRY_KEYS]
    if unknown:
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: unknown "
            f"key{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(repr(key) for key in unknown)} "
            f"(an entry takes {', '.join(ENTRY_KEYS)})")
    if not bridge:
        raise ConfigError(
            f"shared_networks[{entry_name!r}] missing required 'bridge' key"
        )
    _validate_bridge_name(bridge, entry_name)

    mtu = entry["mtu"] if "mtu" in entry else None
    if "mtu" in entry and (
            not isinstance(mtu, int) or isinstance(mtu, bool) or mtu <= 0):
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: 'mtu' must be a positive "
            f"integer, got {mtu!r}"
        )
    # The kernel refused 1-67, and over 65535, only once the bridge was made:
    # on a first up, after the project was registered and its templates built.
    if mtu is not None and mtu < BRIDGE_MIN_MTU:
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: 'mtu' must be at least "
            f"{BRIDGE_MIN_MTU}, the least a Linux bridge takes, got {mtu}")
    if mtu is not None and mtu > BRIDGE_MAX_MTU:
        raise ConfigError(
            f"shared_networks[{entry_name!r}]: 'mtu' must be at most "
            f"{BRIDGE_MAX_MTU}, the most a Linux bridge takes, got {mtu}")

    # Normalised before anything is touched, so a typo cannot leave a
    # freshly created, half-configured bridge behind.
    #
    # Membership rather than ``.get()``: those collapse an explicit
    # ``stp:`` carrying no value into "absent", so a config mistake would
    # silently mean "leave the setting alone" instead of being reported.
    stp_enabled = (_normalise_bool(entry["stp"], entry_name, 'stp')
                   if "stp" in entry else None)
    disable_netfilter = (
        _normalise_bool(entry["disable_netfilter"], entry_name,
                        'disable_netfilter')
        if "disable_netfilter" in entry else None)
    return _Settings(entry_name, bridge, mtu, stp_enabled, disable_netfilter)


def _spelled(value: int | bool) -> str:
    """A setting's value as a config spells it: ``on``, ``off``, ``9000``."""
    return ('on' if value else 'off') if isinstance(value, bool) else str(value)


def _all_settings(shared_networks: dict[str, dict[str, Any]]) -> list[_Settings]:
    """
    :func:`_settings` of every entry of *shared_networks* that is a mapping,
    in order. Two entries may name one bridge, but not set it differently:
    a bridge has one ``mtu``, so whichever entry came last won, and said
    nothing. An entry without the key has no opinion, as between projects
    (:func:`ensure`); the keys of a docker network (``subnet``, ...) are each
    entry's own.

    Raises:
        ConfigError: for the first entry with a key or a value it cannot
            have, or that sets its bridge otherwise than an earlier one.
    """
    entries = [_settings(entry_name, entry)
               for entry_name, entry in shared_networks.items()
               if isinstance(entry, dict)]

    first: dict[tuple[str, str], _Settings] = {}
    for settings in entries:
        differs = []
        for key in ("mtu", "stp", "disable_netfilter"):
            here = getattr(settings, key)
            if here is None:
                continue
            other = first.setdefault((settings.bridge, key), settings)
            there = getattr(other, key)
            if there != here:
                differs.append(f"{key!r} is {_spelled(here)} here and "
                               f"{_spelled(there)} "
                               f"in shared_networks[{other.entry!r}]")
        if differs:
            raise ConfigError(
                f"shared_networks[{settings.entry!r}]: bridge "
                f"{settings.bridge!r} is another entry's too, and they set it "
                f"differently: {', '.join(differs)} (give both the same, or "
                f"set it in one)")
    return entries


def validate(shared_networks: dict[str, dict[str, Any]] | None) -> None:
    """Check every entry of *shared_networks* from the config alone, running
    nothing: the keys and values :func:`ensure` refuses before it touches a
    bridge, and two entries that set one bridge differently.

    ``validate_network_config()`` runs it with the other config-only checks
    of ``provision``, ``up`` and ``update``. Found by :func:`ensure` alone,
    a bad value ended a first ``up`` once the project was registered and its
    templates built, so the ``up`` after the fix needed ``--force``.

    What only the host can answer stays in :func:`ensure`: whether the
    bridge is there, and whether the kernel takes what is written to it. A
    block or an entry that is no mapping is not looked at here: it is the
    file's structure, not a value.

    Raises:
        ConfigError: for the first entry :func:`ensure` refuses, in its
            words.
    """
    if isinstance(shared_networks, dict):
        _all_settings(shared_networks)


def _set_up_bridge(bridge: str, mtu: int | None, stp_enabled: bool | None,
                   needs_sudo: bool) -> None:
    """Make *bridge* if it is not there, bring it up, and give it the
    settings its entry declares (:func:`ensure`)."""
    qbridge = shlex.quote(bridge)

    created = not _bridge_exists(bridge)
    if created:
        log.info(f"creating shared bridge {bridge!r}")
        _run_sudo(f"ip link add name {qbridge} type bridge",
                  needs_sudo=needs_sudo)
    else:
        log.info(f"shared bridge {bridge!r} already present")

    _run_sudo(f"ip link set dev {qbridge} up", needs_sudo=needs_sudo)

    if mtu is not None:
        _run_sudo(f"ip link set dev {qbridge} mtu {mtu}", needs_sudo=needs_sudo)

    # Shared bridge names are global and not namespaced, so writing the
    # default on every run is not a no-op: a project that never mentions
    # `stp` would switch it off for every other project sharing the
    # bridge. Write it only when this project has an opinion -- or when
    # boxman just created the bridge and it needs a defined initial
    # state. `mtu` above is guarded for the same reason.
    if stp_enabled is not None:
        _run_sudo(f"ip link set dev {qbridge} type bridge stp_state "
                  f"{1 if stp_enabled else 0}", needs_sudo=needs_sudo)
    elif created:
        _run_sudo(f"ip link set dev {qbridge} type bridge stp_state 0",
                  needs_sudo=needs_sudo)


def ensure(shared_networks: dict[str, dict[str, Any]] | None) -> None:
    """Ensure every bridge declared in *shared_networks* exists and is up.

    Idempotent for a given declaration, and safe to call repeatedly.

    **API note.** This took a ``use_sudo`` keyword between #164 FBN-12 and this
    change. It is gone rather than deprecated: its only caller passed the
    libvirt provider's flag, which answers a different question and disabled
    sudo for callers who needed it (see :func:`_needs_sudo`). Privilege is
    decided here now, so there is no correct value a caller could pass.

    Across projects it is narrower than that. Bridge names are global and not
    namespaced, and this re-writes whatever settings an entry declares onto
    whichever bridge the name resolves to, so two projects declaring the same
    bridge differently get last-run-wins. What *is* guaranteed across projects
    is that boxman never tears a shared bridge down; agreeing on the settings
    is the callers' problem. Within one project they must agree
    (:func:`_all_settings`). Omitting a key is how an entry stays out of a
    co-tenant's way -- ``stp: false`` is an opinion, no ``stp`` key at all is
    not. ``disable_netfilter`` escapes even that, being a host-global sysctl
    nothing here restores.

    Each entry is a dict with:

    - ``bridge`` (str, required): the Linux bridge name on the host. Must
      match ``^[a-zA-Z0-9_.-]{1,15}$`` (kernel IFNAMSIZ limit);
      :class:`ConfigError` is raised otherwise.
    - ``mtu`` (int, :data:`BRIDGE_MIN_MTU` to :data:`BRIDGE_MAX_MTU`,
      optional): MTU applied to the bridge at ensure time
      (``ip link set dev <br> mtu <n>``). Bridges default to 1500 while
      containerlab veth links default to 9500, so set this (e.g. 9500) on
      bridges that carry jumbo lab traffic to avoid a silent blackhole.
    - ``stp`` (bool, or an ``on``/``off`` spelling, optional): enable STP on
      the bridge. Applied only when
      declared. An entry that omits it leaves the current setting alone on a
      bridge that already exists, and gets STP off on one boxman creates --
      because the name is shared, so writing a default on every run would
      clobber a co-tenant project's explicit choice.
    - ``disable_netfilter`` (bool, or an ``on``/``off`` spelling; default
      **False** when the key is absent): when False (the
      default, decision D8), lab frames are allowed by an idempotent
      per-bridge scoped ``iptables`` accept rule and the host-global
      ``bridge-nf-call-iptables`` is left untouched. When True (an explicit,
      discouraged opt-in), the host-global ``bridge-nf-call-iptables=0`` is
      set instead, with a loud warning — it weakens docker/k8s bridge
      filtering host-wide and is reverted by any reboot / kubelet.

    ``subnet``/``gateway``/``ip_range``/``compose_extra`` may also be
    present; those are consumed by the docker-compose generator (macvlan
    IPAM), not here. Any other key is refused (:data:`ENTRY_KEYS`).

    Raises:
        ConfigError: an entry :func:`validate` refuses, before any bridge is
            touched.
        NetworkError: the host refused a command (:func:`_host_refusal`).
            The bridges done so far stay; the next run goes over them again.
    """
    if not shared_networks:
        return

    # Derived from the process rather than taken from configuration --
    # see _needs_sudo(). Resolved once so a single run cannot be
    # internally inconsistent.
    needs_sudo = _needs_sudo()

    # Every entry read before any bridge is touched: a bad second entry was
    # found once the first one's bridge was made and up.
    entries = _all_settings(shared_networks)

    globally_disabled: list[tuple[str, str]] = []
    for entry_name, bridge, mtu, stp_enabled, disable_netfilter in entries:
        with _host_refusal(f"shared_networks[{entry_name!r}]: could not set "
                           f"up bridge {bridge!r}"):
            _set_up_bridge(bridge, mtu, stp_enabled, needs_sudo)
            # Decision D8: default to scoped per-bridge accept rules; the
            # host-global sysctl disable is an explicit opt-in.
            if disable_netfilter:
                globally_disabled.append((entry_name, bridge))
            else:
                _ensure_scoped_accept(bridge, needs_sudo=needs_sudo)

    if globally_disabled:
        log.warning(
            f"disable_netfilter: true set for shared bridge(s) "
            f"{', '.join(repr(b) for _name, b in globally_disabled)} — setting the "
            f"host-global bridge-nf-call-iptables=0. This weakens docker/k8s "
            f"bridge filtering HOST-WIDE, is reverted by any reboot "
            f"(br_netfilter defaults the sysctl to 1 on load) and by kubelet "
            f"on kubernetes hosts. Prefer the default (scoped per-bridge accept "
            f"rules) — drop 'disable_netfilter: true' unless you specifically "
            f"need the global disable."
        )
        nf_path = NF_CALL_IPTABLES
        if nf_path.exists():
            asked = ', '.join(f"shared_networks[{name!r}]"
                              for name, _bridge in globally_disabled)
            with _host_refusal(f"{asked}: could not apply disable_netfilter"):
                _set_sysfs(str(nf_path), "0", needs_sudo=needs_sudo)
        else:
            log.warning(
                "br_netfilter not loaded; skipping bridge-nf-call-iptables=0. "
                "If lab traffic is dropped, run `sudo modprobe br_netfilter` "
                "and retry."
            )


def _link_now(name: str) -> dict[str, int | bool | None] | None:
    """What the link *name* has of the settings :func:`ensure` writes
    (``up``, ``stp``, ``mtu``), None for one the output does not show; None
    when there is no such link. Any user may ask (:func:`_bridge_exists`)."""
    shown = run(f"ip -d link show dev {shlex.quote(name)}", warn=True, hide=True)
    if not shown.ok:
        return None
    flags = re.search(r"<([^>]*)>", shown.stdout)
    stp = re.search(r"\bstp_state (\d+)", shown.stdout)
    mtu = re.search(r"\bmtu (\d+)", shown.stdout)
    return {"up": "UP" in flags[1].split(",") if flags else None,
            "stp": stp[1] != "0" if stp else None,
            "mtu": int(mtu[1]) if mtu else None}


def plan(shared_networks: dict[str, dict[str, Any]] | None) -> None:
    """
    Say what :func:`ensure` would do to the host, a line for each bridge it
    would make or set, and do none of it: for ``update --dry-run``.

    It asks the host only what any user may, so a preview wants no password.
    Whether the accept rule is there takes root to ask: that line says so. A
    thing :func:`ensure` starts to do to the host needs its line here.

    Raises:
        ConfigError: an entry :func:`validate` refuses.
    """
    wanted: dict[str, dict[str, int | bool]] = {}
    accepting: list[str] = []
    disabling: list[str] = []
    for settings in _all_settings(shared_networks or {}):
        want = wanted.setdefault(settings.bridge, {})
        want.update({key: getattr(settings, key) for key in ("stp", "mtu")
                     if getattr(settings, key) is not None})
        bridges = disabling if settings.disable_netfilter else accepting
        if repr(settings.bridge) not in bridges:
            bridges.append(repr(settings.bridge))

    def said(key: str, value: int | bool) -> str:
        return ('up' if value else 'down') if key == "up" else _spelled(value)

    for bridge, want in wanted.items():
        now = _link_now(bridge)
        if now is None:
            # stp is written on a bridge boxman makes, whoever has an opinion
            made = {"stp": False, **want}
            log.status(
                f"[dry-run] would create shared bridge {bridge!r} "
                f"({', '.join(f'{k} {said(k, v)}' for k, v in made.items())})")
            continue
        changes = [
            (said(key, value) if key == "up" else f"{key} {said(key, value)}")
            + (f" (now {said(key, now[key])})" if now[key] is not None else "")
            for key, value in {"up": True, "mtu": want.get("mtu"),
                               "stp": want.get("stp")}.items()
            if value is not None and value != now[key]]
        if changes:
            log.status(f"[dry-run] would set shared bridge {bridge!r}: "
                       f"{', '.join(changes)}")
        else:
            log.info(f"[dry-run] shared bridge {bridge!r} is as the config "
                     f"has it")

    if accepting:
        log.status(
            f"[dry-run] would let bridged traffic through iptables on shared "
            f"bridge(s) {', '.join(accepting)}, where the rule is not there "
            f"yet (not looked up: that takes root)")
    if disabling:
        whose = f"for shared bridge(s) {', '.join(disabling)} (disable_netfilter)"
        try:
            value = NF_CALL_IPTABLES.read_text().strip()
        except FileNotFoundError:
            log.status(f"[dry-run] would not set bridge-nf-call-iptables, "
                       f"{whose}: br_netfilter is not loaded")
        except OSError:
            log.status(f"[dry-run] would set the host-wide "
                       f"bridge-nf-call-iptables to 0, {whose}")
        else:
            if value != "0":
                log.status(f"[dry-run] would set the host-wide "
                           f"bridge-nf-call-iptables to 0 (now {value}), "
                           f"{whose}")


def is_shared_bridge(name: str,
                     shared_networks: dict[str, dict[str, Any]] | None) -> bool:
    """Return True iff *name* is a key in *shared_networks*."""
    if not shared_networks:
        return False
    return name in shared_networks


def resolve_bridge(name: str,
                   shared_networks: dict[str, dict[str, Any]] | None) -> str:
    """Return the underlying host bridge name for a shared_networks key.

    Raises ``KeyError`` if *name* is not a shared network.
    """
    if not shared_networks or name not in shared_networks:
        raise KeyError(f"{name!r} is not a shared_networks entry")
    bridge = shared_networks[name].get("bridge")
    if not bridge:
        raise ValueError(
            f"shared_networks[{name!r}] missing required 'bridge' key"
        )
    return bridge
