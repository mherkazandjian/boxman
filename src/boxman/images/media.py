"""``cdroms:`` entries as the config gives them: the mark of an install-only
medium, and the path media are compared by."""

from __future__ import annotations

import os
from typing import Any

#: the ``cdroms:`` key that marks an entry install-only
INSTALL_ONLY_KEY = 'install_only'


def is_install_only(entry: Any) -> bool:
    """Whether a ``cdroms:`` entry is marked ``install_only: true``.

    Only the literal ``true``: anything else is refused by the config
    validation before it gets here, and a bare-string entry has nowhere to
    carry the key.
    """
    return isinstance(entry, dict) and entry.get(INSTALL_ONLY_KEY) is True


def media_path(source: str) -> str:
    """A medium's path the way the differ compares them."""
    return os.path.abspath(os.path.expanduser(source))
