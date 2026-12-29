"""
``LibVirtSession.domains()``: every domain on the connection, running or
not, by name and UUID, as ``snapshot prune`` reads them. Run as it is, with
``virsh list`` answered by its words (``fake_shell``); the prune tests
answer the member from a double.

Each answer is for a listing of every domain, ``--all``, by ``--uuid`` and
``--name``: a listing asked for otherwise has none, and fails the test.
"""

from __future__ import annotations

import pytest

from boxman.providers.libvirt.session import LibVirtSession
from conftest import domain_listing, domain_uuid


def _session() -> LibVirtSession:
    return LibVirtSession(config={"provider": {"libvirt": {}}})


def _listing(fake_shell, **answer) -> None:
    """Answer ``virsh list --all --uuid --name``, its flags in any order,
    with *answer*."""
    fake_shell.on("virsh", "list", when=lambda call: {
        "--all", "--uuid", "--name"} <= set(call.argv), **answer)


class TestTheDomainsOnTheConnection:

    def test_each_is_its_name_and_uuid_in_the_order_listed(self, fake_shell):
        _listing(fake_shell, does=lambda call: domain_listing(
            tuple(call.argv), "vm02", "vm01"))

        assert _session().domains() == [
            ("vm02", domain_uuid("vm02")), ("vm01", domain_uuid("vm01"))]

    def test_a_uuid_is_read_in_lower_case_a_name_without_blanks_around_it(
            self, fake_shell):
        uid = domain_uuid("vm01")
        _listing(fake_shell, stdout=f" {uid.upper()}   vm01  \n\n")

        assert _session().domains() == [("vm01", uid)]

    def test_none_at_all_is_an_empty_list(self, fake_shell):
        """libvirt 10 ends the list with a blank line, which is no
        domain."""
        _listing(fake_shell, stdout="\n")

        assert _session().domains() == []

    @pytest.mark.parametrize("flags", [("--name",), ("--uuid",), ()],
                             ids=["names-only", "uuids-only", "table"])
    def test_a_line_that_is_not_a_uuid_and_a_name_is_none(
            self, fake_shell, flags):
        """What cannot be read as the listing asked for is not a list of
        fewer domains."""
        _listing(fake_shell, stdout=domain_listing(flags, "vm01", "vm02"))

        assert _session().domains() is None

    def test_a_listing_virsh_could_not_give_is_none_not_an_empty_list(
            self, fake_shell):
        _listing(fake_shell, code=1, stderr=(
            "error: failed to connect to the hypervisor\n"
            "error: Failed to connect socket to "
            "'/var/run/libvirt/libvirt-sock': Connection refused\n"))

        assert _session().domains() is None
