"""
The three fail-closed "is this domain gone?" checks read a
``virsh list --all --name`` the same way, and each fails in its own.

``DestroyVM.confirm_absent``, ``CloneVM._confirm_clone_absent`` and
``DirectInstallVM._domain_absent`` each decide whether a disk may be
removed. All three accept only a listing that succeeded and does not show
the name. They differ in how the listing is asked for and in what an error
of asking does: that difference is pinned here per check.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from boxman.exceptions import ConfigError
from boxman.providers.libvirt.bare_vm import BareVM
from boxman.providers.libvirt.clone_vm import CloneVM
from boxman.providers.libvirt.destroy_vm import DestroyVM
from boxman.utils.shell import ENGLISH
from fakes.shell import FakeShell

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("private_tempdir")]

NAME = "vm01"


def _listing(stdout: str | None = "", ok: bool = True) -> MagicMock:
    r = MagicMock(name="invoke.Result")
    r.stdout = stdout
    r.stderr = ""
    r.ok = ok
    r.failed = not ok
    r.return_code = 0 if ok else 1
    return r


class _Check:
    """One of the three checks: how to ask it, with the listing answered by
    *answer* (a result to return, or an exception to raise)."""

    #: exceptions of asking that the check itself turns into "not confirmed"
    swallows: tuple = ()

    def ask(self, tmp_path: Path, answer):
        raise NotImplementedError

    @staticmethod
    def _mock(answer) -> dict:
        if isinstance(answer, BaseException):
            return {"side_effect": answer}
        return {"return_value": answer}


class _Destroy(_Check):
    swallows = (RuntimeError,)

    def ask(self, tmp_path, answer):
        dv = DestroyVM(name=NAME, provider_config={"use_sudo": False})
        with patch.object(dv.virsh, "execute", **self._mock(answer)) as asked:
            got = dv.confirm_absent()
        asked.assert_called_once_with("list", "--all", "--name", warn=True)
        return got


class _Clone(_Check):
    swallows = (RuntimeError, ValueError, ConfigError, OSError)

    def ask(self, tmp_path, answer):
        clone = CloneVM(src_vm_name="template-base", new_vm_name=NAME,
                        info={"network_adapters": [{"network": "default"}]},
                        workdir=str(tmp_path),
                        provider_config={"use_sudo": False})
        with patch.object(clone.virsh, "execute", **self._mock(answer)) as asked:
            got = clone._confirm_clone_absent()
        asked.assert_called_once_with("list", "--all", "--name", warn=True)
        return got


class _Direct(_Check):
    swallows = ()

    def ask(self, tmp_path, answer):
        vm = BareVM(vm_name=NAME,
                    info={"disk_size": "1G", "networks": [{"name": "default"}]},
                    provider_config={"use_sudo": False, "uri": "qemu:///system"},
                    workdir=str(tmp_path))
        with FakeShell() as shell:
            if isinstance(answer, BaseException):
                shell.on("virsh", "list", raises=answer)
            else:
                shell.on("virsh", "list", stdout=answer.stdout,
                         code=answer.return_code)
            got = vm._domain_absent()
        # asked through the shell itself, not through virsh.execute
        (asked,) = shell.calls
        assert asked.command == (
            f"{ENGLISH} virsh -c qemu:///system list --all --name")
        assert (asked.kwargs["hide"], asked.kwargs["warn"]) == (True, True)
        return got


CHECKS = {"destroy": _Destroy(), "clone": _Clone(), "direct": _Direct()}


@pytest.fixture(params=sorted(CHECKS))
def check(request) -> _Check:
    return CHECKS[request.param]


class TestWhatTheListingProves:

    def test_a_listing_without_the_name_confirms_it_gone(self, check, tmp_path):
        assert check.ask(tmp_path, _listing("other01\nother02\n")) is True

    def test_an_empty_listing_confirms_it_gone(self, check, tmp_path):
        assert check.ask(tmp_path, _listing("")) is True
        assert check.ask(tmp_path, _listing("\n\n")) is True

    def test_a_listing_with_no_output_at_all_confirms_it_gone(self, check, tmp_path):
        assert check.ask(tmp_path, _listing(None)) is True

    def test_a_listing_showing_the_name_does_not(self, check, tmp_path):
        assert check.ask(tmp_path, _listing(f"other01\n{NAME}\n")) is False

    def test_the_name_is_read_without_the_space_around_it(self, check, tmp_path):
        assert check.ask(tmp_path, _listing(f"\n  {NAME} \t\r\n\nother\n")) is False

    @pytest.mark.parametrize("other", [NAME + "0", "x" + NAME, NAME.upper(),
                                       NAME[:-1], f"a {NAME}"])
    def test_only_the_whole_name_counts(self, check, tmp_path, other):
        assert check.ask(tmp_path, _listing(f"{other}\n")) is True

    def test_a_failed_listing_proves_nothing(self, check, tmp_path):
        # even one whose output does not show the name
        assert check.ask(tmp_path, _listing("other01\n", ok=False)) is False
        assert check.ask(tmp_path, _listing("", ok=False)) is False
        assert check.ask(tmp_path, _listing(None, ok=False)) is False


class TestWhatAnErrorOfAskingDoes:
    """Each check has its own: clone runs inside a cleanup whose own error
    must not be replaced, destroy takes a failed command only, and direct
    install catches nothing."""

    ERRORS = [RuntimeError("virsh failed"), ValueError("unsupported runtime"),
              ConfigError("no runtime_container"), OSError("no shell")]

    @pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
    def test_it_is_not_confirmed_or_it_is_raised(self, check, tmp_path, error):
        if isinstance(error, check.swallows):
            assert check.ask(tmp_path, error) is False
        else:
            with pytest.raises(type(error)) as raised:
                check.ask(tmp_path, error)
            assert raised.value is error

    def test_an_interrupt_is_never_swallowed(self, check, tmp_path):
        with pytest.raises(KeyboardInterrupt):
            check.ask(tmp_path, KeyboardInterrupt())

    def test_which_errors_each_check_swallows(self):
        assert {name: [type(e).__name__ for e in self.ERRORS
                       if isinstance(e, c.swallows)]
                for name, c in CHECKS.items()} == {
            "destroy": ["RuntimeError"],
            "clone": ["RuntimeError", "ValueError", "ConfigError", "OSError"],
            "direct": [],
        }
