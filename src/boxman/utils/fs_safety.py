"""What a caller that removes files asks the filesystem first: which file a
name is, whether it is there at all, where the mounts are; and a removal
that takes only the file it was told. It runs no command."""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Iterable


def file_identities(paths: Iterable[str]) -> dict[str, tuple[int, int]]:
    """
    ``(st_dev, st_ino)`` of each path that exists, without following a
    final symlink. Paths that cannot be inspected are left out, so they can
    never match later.
    """
    identities = {}
    for path in paths:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        identities[path] = (st.st_dev, st.st_ino)
    return identities


def _directory_identities(directories: Iterable[str],
                          ) -> tuple[set[tuple[int, int]], dict[str, OSError]]:
    """
    ``(st_dev, st_ino)`` of each of *directories* that exists, links followed
    by the filesystem — never a path folded by its spelling, which
    ``os.path.realpath`` does past a link it cannot read — and, apart, each
    one that could not be looked up for a reason other than not existing.
    """
    identities: set[tuple[int, int]] = set()
    unreadable: dict[str, OSError] = {}
    for directory in directories:
        try:
            st = os.stat(os.path.expanduser(directory))
        except FileNotFoundError:
            continue
        except OSError as exc:
            unreadable[directory] = exc
            continue
        identities.add((st.st_dev, st.st_ino))
    return identities, unreadable


#: the kernel's table of the mounts this process sees
MOUNTINFO = "/proc/self/mountinfo"

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def mount_points(mountinfo: str) -> set[str] | None:
    """
    Every mount point the *mountinfo* table lists, unescaped as the kernel
    escapes them (a space as ``\\040``), or None when it cannot be read.
    """
    try:
        # undecodable bytes as os.fsdecode() gives them in a path; only a
        # line feed ends a line, which the kernel escapes in a mount point,
        # while a carriage return and the like are left as they are
        with open(mountinfo, encoding="utf-8", errors="surrogateescape",
                  newline="") as fh:
            lines = fh.read().split("\n")
    except OSError:
        return None
    return {_OCTAL_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)),
                              line.split(" ")[4])
            for line in lines if line.count(" ") >= 4}


def entry_exists(path: str) -> bool:
    """
    Whether *path* has a directory entry (a dangling symlink counts).

    Only ``FileNotFoundError`` is absence. ``os.path.lexists`` answers
    ``False`` for an entry that cannot be looked up at all — a directory on
    the way that cannot be searched, a component that is not a directory, a
    symlink loop — and a retried teardown that took an unsearchable locator
    directory for "no locator" fell back to deleting by name what the
    inventory protected (#208).

    Raises:
        OSError: If it cannot be looked up for any other reason, for the
            caller to fail closed on.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _may_exist(path: str) -> bool:
    """``False`` only when *path* is confirmed absent (:func:`entry_exists`):
    one that cannot be looked up may still be there, so it is kept."""
    try:
        return entry_exists(path)
    except OSError:
        return True


def remove_if_unchanged(path: str,
                        identity: tuple[int, int] | None,
                        ) -> tuple[str, str | None]:
    """
    Unlink *path* only if it is still the file *identity* names.

    Comparing a stat of the pathname and then unlinking the pathname
    deletes whatever replaced the file in between. Instead the entry is
    moved into a private directory beside it — the same filesystem, so the
    rename is atomic — and only that moved entry is checked and unlinked; a
    writer that recreates the name meanwhile is never touched. A moved
    entry that is not the attached file goes back under its name with a
    link, which fails rather than replaces, so a name taken again in the
    meantime is never overwritten.

    Returns:
        ``(outcome, where)``: ``"removed"``; ``"restored"`` (it was not the
        attached file and is back under its name); ``"stranded"`` (it was
        not the attached file and the name was taken again, so it stays at
        *where*, inside the private directory); or ``"gone"`` (someone
        removed it first).

    Raises:
        OSError: If it could not be moved aside for any other reason, the
            private directory having gone too among them; it is left as it
            was.
    """
    directory, name = os.path.split(path)
    # mkdtemp makes it under *directory* as given, but since Python 3.12
    # returns its name made absolute, and that folds ``link/..`` as text
    # into what can be another directory: only the last component is kept
    # (#257)
    private = os.path.join(directory, os.path.basename(
        tempfile.mkdtemp(prefix=".boxman-removing-", dir=directory)))
    moved = os.path.join(private, name)
    try:
        os.rename(path, moved)
    except OSError as exc:
        # Nothing was moved, so the private directory is still empty: a
        # plain rmdir (never a recursive delete) removes it, and a failure
        # there must not hide why the rename failed.
        with contextlib.suppress(OSError):
            os.rmdir(private)
        # what is missing can be the private directory: only a file
        # confirmed absent is gone
        if isinstance(exc, FileNotFoundError) and not _may_exist(path):
            return "gone", None
        raise
    st = os.lstat(moved)
    if (st.st_dev, st.st_ino) == identity:
        os.unlink(moved)
        os.rmdir(private)
        return "removed", None
    try:
        os.link(moved, path, follow_symlinks=False)
    except OSError:
        return "stranded", moved
    os.unlink(moved)
    os.rmdir(private)
    return "restored", None


def identity_of(path: str) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of *path* itself, a link not followed; None when
    it cannot be read."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)
