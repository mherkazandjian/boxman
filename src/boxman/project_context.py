"""What a provider session is told of the project it works for."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from boxman.config_cache import BoxmanCache
    from boxman.runtime.base import RuntimeBase


@dataclass(frozen=True)
class ProjectContext:
    """
    The project a session works for, handed to it once it is made
    (``BoxmanManager.project_context``). A session reads these and never the
    manager. All of them are settled before the first session is made.
    """

    #: the project's name; None without a project (``import-image``)
    project: str | None

    #: the project config's path as it was given; None without a project
    config_path: str | None

    #: the runtime's name as it was given, alias or not: the projects cache
    #: records it so, and it is compared with what the cache has
    runtime_name: str

    #: the runtime itself, bound to the project
    runtime: RuntimeBase

    #: the projects cache, the one the manager reads and writes
    cache: BoxmanCache
