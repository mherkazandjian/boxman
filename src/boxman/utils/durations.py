"""Durations as the command line writes them (``--min-age``): whole seconds,
or a number and ``s``, ``m``, ``h`` or ``d``."""

from __future__ import annotations

import re


def parse_duration(text: str) -> int:
    """
    ``--min-age``: whole seconds, or a number followed by ``s``, ``m``,
    ``h`` or ``d``. 0 is allowed.

    Raises:
        ValueError: anything else.
    """
    match = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(text))
    if match is None:
        raise ValueError(f"not a duration: {text!r} (say 3600, 30m, 1h or "
                         f"2d)")
    unit = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    return int(match.group(1)) * unit


def format_duration(seconds: float) -> str:
    """*seconds* the way ``--min-age`` takes them, in the largest unit that
    divides them, or rounded down to minutes past an hour."""
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    if seconds >= 3600:
        return f"{seconds // 3600}h{seconds % 3600 // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"
