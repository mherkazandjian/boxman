"""
Test doubles more than one test file uses.

Import them by bare name, as ``from fakes.libvirt_host import FakeHost``:
``tests/`` has no ``__init__.py``, so pytest puts it on ``sys.path``, the same
way ``from conftest import ...`` works. Not as ``tests.fakes``: that would be a
second copy of the module, and :mod:`fakes.libvirt_pools` keeps state in its own.

Each double answers for one scenario family and fails the test on a call it
does not model. That strictness is part of what its tests check, so the
doubles here are kept apart, not merged.
"""
