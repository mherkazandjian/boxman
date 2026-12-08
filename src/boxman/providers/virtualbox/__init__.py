"""
VirtualBox provider package.

A :class:`~boxman.providers.virtualbox.session.VirtualBoxSession` that
satisfies the :class:`boxman.abstract.providers.ProviderSession` protocol and
reads the provider's config block, and a fixed ``VBoxManage`` command runner
in :mod:`~boxman.providers.virtualbox.commands`. No operation is built yet:
each raises :class:`~boxman.providers.virtualbox.session.VirtualBoxNotImplementedError`.
The phases that build them add the modules they need, as
:mod:`boxman.providers.libvirt` has them.
"""

from __future__ import annotations

from .session import VirtualBoxNotImplementedError, VirtualBoxSession

__all__ = ['VirtualBoxNotImplementedError', 'VirtualBoxSession']
