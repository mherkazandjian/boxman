"""
Shared parsers for ``virsh`` tabular output.

``virsh domblklist --details`` and ``virsh domiflist`` print fixed-column
tables with a header row and a dashed separator row.  The parsers below
skip both, tolerate empty output, and — for ``domblklist`` — split the
Source column with ``maxsplit=3`` so disk paths containing spaces survive
(a trailing ``-`` printed by virsh for an empty source is kept verbatim;
a genuinely missing column comes back as ``None``).
"""

import re
from typing import NamedTuple

#: ``domblklist --details`` Type values whose Source is a path on this
#: host — for ``volume``, once :meth:`LibVirtSession.vm_storage_devices`
#: has resolved the pool volume it names to its path.
LOCAL_SOURCE_TYPES = frozenset({'file', 'block', 'volume'})

#: Type values whose Source names a remote image (RBD, iSCSI, NBD, ...),
#: never a file on this host. Any type in neither set fails closed.
REMOTE_SOURCE_TYPES = frozenset({'network'})


class DomblkRow(NamedTuple):
    """One row of ``virsh domblklist --details`` output."""

    type: str          # file, block, ...
    device: str        # disk, cdrom, ...
    target: str        # vda, hda, ...
    source: str | None  # path, '-' for an empty slot, None if column missing


class DomifRow(NamedTuple):
    """One row of ``virsh domiflist`` output."""

    interface: str     # vnet0, ...
    type: str          # network, bridge, direct, ...
    source: str        # network/bridge name
    model: str         # virtio, ...
    mac: str


class DomifaddrRow(NamedTuple):
    """One row of ``virsh domifaddr`` output."""

    name: str          # vnet0 (lease, arp) or enp1s0 (agent)
    mac: str           # lower case; '-' when virsh printed none
    address: str       # as printed: 192.168.1.5/24, N/A, -
    continued: bool    # a further address of the interface of the row before


def parse_domblklist(output: str) -> list[DomblkRow]:
    """
    Parse ``virsh domblklist --details`` output into rows.

    Header and separator lines are skipped, as are lines with fewer than
    three columns.  The Source column is split with ``maxsplit=3`` so
    paths containing spaces survive; a missing Source column yields
    ``None`` (virsh prints ``-`` for an empty slot, which is kept as-is).
    """
    rows = []
    for line in output.splitlines():
        if _is_header_or_separator(line):
            continue
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        rows.append(DomblkRow(
            type=parts[0],
            device=parts[1],
            target=parts[2],
            source=parts[3] if len(parts) >= 4 else None,
        ))
    return rows


def parse_domblklist_strict(output: str) -> list[DomblkRow] | None:
    """
    Like :func:`parse_domblklist`, but ``None`` when any data line cannot
    be read as a row with a Source column.

    :func:`parse_domblklist` skips a short line and reports a missing
    Source as ``None``, which is right for callers that look for one
    device. A caller that needs the *complete* set of sources cannot tell
    an absent device from an unreadable line, so it gets ``None`` instead.
    An explicitly empty slot (virsh prints ``-``) is a complete answer and
    is kept as ``-``.
    """
    rows = parse_domblklist(output)
    data_lines = [line for line in output.splitlines()
                  if not _is_header_or_separator(line)]
    if len(rows) != len(data_lines):
        return None
    if any(row.source is None for row in rows):
        return None
    return rows


def parse_domiflist(output: str) -> list[DomifRow]:
    """
    Parse ``virsh domiflist`` output into rows.

    Header and separator lines are skipped, as are lines with fewer than
    three columns; rows short of the full five columns are padded with
    ``-`` so callers can read any column uniformly.
    """
    rows = []
    for line in output.splitlines():
        if _is_header_or_separator(line):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        parts += ['-'] * (5 - len(parts))
        rows.append(DomifRow(
            interface=parts[0],
            type=parts[1],
            source=parts[2],
            model=parts[3],
            mac=parts[4],
        ))
    return rows


def parse_domifaddr(output: str) -> list[DomifaddrRow]:
    """
    Parse ``virsh domifaddr`` output into rows.

    The two heading lines are skipped, as are lines with fewer than four
    columns. An interface with more than one address has a row for each, and
    virsh prints ``-`` for the name and the MAC on the rows after its first:
    those come back with the name and the MAC of the interface they belong
    to, and ``continued`` set.
    """
    rows = []
    name, mac = '-', '-'
    for line in output.strip().split('\n')[2:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        continued = parts[0] == '-'
        if not continued:
            name, mac = parts[0], parts[1].lower()
        rows.append(DomifaddrRow(name=name, mac=mac, address=parts[3],
                                 continued=continued))
    return rows


def listed_domain_names(listing) -> set[str] | None:
    """
    The domain names a ``virsh list --all --name`` printed, or ``None`` when
    the listing failed: a listing that failed names nothing, which is not a
    listing of no domains.

    *listing* is the command's result. What ``None`` means, and what an
    error of running the command does, is each caller's to decide.
    """
    if not listing.ok:
        return None
    return {
        line.strip()
        for line in (listing.stdout or "").splitlines()
        if line.strip()
    }


def _is_header_or_separator(line: str) -> bool:
    """True for the table's header row and its dashed separator row."""
    stripped = line.strip()
    if not stripped:
        return True
    if set(stripped) <= {'-', ' '}:
        return True
    first = stripped.split(None, 1)[0]
    return first in ('Type', 'Device', 'Target', 'Source', 'Interface')


#: a domain's UUID, as ``virsh list --uuid`` prints it
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                   re.IGNORECASE)


def parse_domain_listing(output: str) -> list[tuple[str, str]] | None:
    """
    The ``(name, uuid)`` of every domain ``virsh list --uuid --name``
    printed in *output* — one ``<uuid> <name>`` line each, and a blank
    line to end them on libvirt 10; blanks around a name are not part of
    it — in the order listed, the UUID in lower case; ``None`` when a line
    is not one.
    """
    listed = []
    for line in output.splitlines():
        uid, _, name = line.strip().partition(" ")
        if not uid:
            continue
        name = name.strip()
        if not _UUID.fullmatch(uid) or not name:
            return None
        listed.append((name, uid.lower()))
    return listed
