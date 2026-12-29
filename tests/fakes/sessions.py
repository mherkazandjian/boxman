"""
A double of each provider's session, built from the session class itself.

A bare ``MagicMock()`` put where a session goes answers any name and any
call: a test keeps passing against a method no session has, or against one
called with arguments the real method does not take. :func:`session_double`
is ``create_autospec`` of the class :data:`boxman.providers.PROVIDERS` builds
for the provider. A name the class does not have raises ``AttributeError``,
and a call its method would not take raises ``TypeError``, as on the real
session. Everything else is a mock with the real member's signature, answered
and read back as a ``MagicMock``'s is (``session.start_vm.return_value =
True``, ``session.destroy_vm.assert_called_once_with(...)``).

The config surface is not mocked. ``provider_config`` is a dict, and ``uri``
and ``use_sudo`` read it and write it through the class's own properties, so
``session.provider_config = {"use_sudo": True}`` is seen by
``session.use_sudo``. ``config``, ``logger`` and ``project_context`` are what the
constructor makes them.

A member whose body only asks the session itself (:data:`RUN_ON_THE_DOUBLE`)
is run, against the double: a test answers the members it asks, as it
would if the manager asked them, and reads back what was asked. Its own
call is recorded too.

A double is one provider's session. A test whose manager holds sessions of
two providers needs a double of each: some members are libvirt's alone and
some docker-compose's alone, and a double of the wrong class says so.

``create_autospec`` of a class makes a mock of every method at once, about
260 mocks for libvirt's, and a test asks for a few. The double makes each
when it is first asked for, the way ``create_autospec`` itself does for a
class's other attributes, and attaches it to the double, so its calls are
the double's ``mock_calls`` as they would be.
"""

from __future__ import annotations

import functools
import inspect
from typing import Any
from unittest.mock import DEFAULT, NonCallableMagicMock, create_autospec

from boxman.providers import PROVIDERS

#: the members of the config surface whose values are real, not mocks
SURFACE = ("provider_config", "uri", "use_sudo")

#: by provider, the members whose body only asks the session itself: the
#: double runs the body, with itself as the session (``update_vm``: one VM's
#: update, ``providers/libvirt/vm_update.py``; ``teardown_vm``: one VM's
#: teardown, which also calls the directory readers it is handed,
#: ``providers/libvirt/vm_teardown.py``; ``collapse_vm`` / ``compact_vm``:
#: the workers of ``snapshot collapse`` and ``storage compact``, which build
#: the libvirt managers they need, ``providers/libvirt/storage_workers.py``;
#: ``vm_disk_paths``; ``ensure_memory_snapshot_dir`` /
#: ``ensure_disk_snapshot_dir``: the directories a snapshot take writes to,
#: ``providers/libvirt/snapshot_dirs.py``; ``prune_plan`` / ``prune_apply``:
#: ``snapshot prune``'s plan and removal, ``providers/libvirt/prune_plan.py``;
#: ``pools_on_trees`` / ``retire_pools``: the pools on the trees ``destroy``
#: removes, and ``pool_target_status`` / ``pool_stale`` /
#: ``pool_not_prunable``: the gates of ``storage pools --prune``, both in
#: ``providers/libvirt/storage_pools.py``)
RUN_ON_THE_DOUBLE = {"libvirt": frozenset({
    "update_vm", "teardown_vm", "collapse_vm", "compact_vm", "vm_disk_paths",
    "ensure_memory_snapshot_dir", "ensure_disk_snapshot_dir", "prune_plan",
    "prune_apply", "pools_on_trees", "retire_pools", "pool_target_status",
    "pool_stale", "pool_not_prunable"})}


class _SessionDouble(NonCallableMagicMock):
    """A mock spec'd on a session class whose members are autospec'd when
    they are first asked for."""

    def _get_child_mock(self, /, **kw):
        name = kw.get("name")
        real = self.__dict__.get("_double_of")
        found = None if real is None or name is None else (
            inspect.getattr_static(type(real), name, None))
        if found is None:
            return super()._get_child_mock(**kw)
        if inspect.isfunction(found) or isinstance(found, (
                staticmethod, classmethod)) or callable(getattr(
                    type(real), name)):
            # the bound member: its signature is the one a caller uses
            child = create_autospec(getattr(real, name))
        else:
            child = create_autospec(getattr(type(real), name), instance=True)
        self.attach_mock(child, name)
        if inspect.isfunction(child):
            self.__dict__.setdefault("_double_methods", {})[name] = child
            self._run_on_the_double(name, child)
        return child

    def _run_on_the_double(self, name, child):
        """Make *child* run the member's own body when the class's member
        is one of :data:`RUN_ON_THE_DOUBLE`."""
        cls = type(self.__dict__["_double_of"])
        if name in RUN_ON_THE_DOUBLE.get(cls.provider_key, ()):
            child.side_effect = functools.partial(getattr(cls, name), self)

    def reset_mock(self, *args, return_value=False, side_effect=False,
                   **kwargs):
        # What create_autospec gives for a method checks the call and hands
        # it to a mock, ``.mock``, which reads its answer from the function.
        # Reset that mock, as the double would reset a mock of a method it
        # had made itself: the function's own reset_mock takes none of the
        # arguments a parent passes it.
        for name, child in self.__dict__.get("_double_methods", {}).items():
            if return_value:
                child.return_value = DEFAULT
            if side_effect:
                child.side_effect = None
            self._mock_children[name] = child.mock
        super().reset_mock(*args, return_value=return_value,
                           side_effect=side_effect, **kwargs)
        if return_value:
            for child in self.__dict__.get("_double_methods", {}).values():
                # asked for, the mock makes a fresh one and hands it back
                child.mock.return_value  # noqa: B018 - asked for its effect
        if side_effect:
            for name, child in self.__dict__.get("_double_methods",
                                                  {}).items():
                self._run_on_the_double(name, child)


def session_class(provider_type: str) -> type:
    """The class of the session :data:`PROVIDERS` builds for *provider_type*.

    The session is built to find it: building one runs no command and opens
    no connection (``SessionConfigMixin``)."""
    return type(PROVIDERS[provider_type].factory({}))


def session_double(provider_type: str = "libvirt",
                   provider_config: dict[str, Any] | None = None,
                   ) -> NonCallableMagicMock:
    """
    A double of *provider_type*'s session.

    Args:
        provider_type: A key of :data:`PROVIDERS`.
        provider_config: The provider's block of the config, which a real
            session would have been given. ``uri`` and ``use_sudo`` fall
            back to the class's defaults where it has none.

    Returns:
        The double. ``isinstance`` takes it for the session class, and for
        ``ProviderSession``.
    """
    cls = session_class(provider_type)
    real = cls({"provider": {cls.provider_key: dict(provider_config or {})}})
    double = _SessionDouble(spec=cls)
    double._double_of = real
    # Every mock has a class of its own, so the surface's properties can be
    # put on it without touching another double's.
    for name in SURFACE:
        setattr(type(double), name, inspect.getattr_static(cls, name))
    double._provider_config = real.provider_config
    double.default_uri = cls.default_uri
    double.provider_key = cls.provider_key
    double.config = real.config
    double.logger = real.logger
    double.project_context = real.project_context
    return double
