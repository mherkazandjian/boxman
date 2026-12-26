"""
``storage compress-snapshots``: the memory images of each selected VM's
snapshots compressed, or decompressed, by its cluster's session, at the
level asked for, and what was done said per VM.

Which VMs are selected is ``test_vm_scoping.py``'s, the refusal for a
provider without ``storage`` is ``test_capabilities.py``'s, and what one that
failed in part says is ``test_reports_print_by_default.py``'s.
"""

from __future__ import annotations

import types
from unittest.mock import call

import pytest

from conftest import make_bare_manager
from fakes.sessions import session_double

VMS = ["bprj__demo__bprj_c1_node01", "bprj__demo__bprj_c1_node02"]


@pytest.mark.parametrize("decompress", [False, True],
                         ids=["compress", "decompress"])
def test_each_vm_is_asked_of_its_session_at_the_level_given(
        tmp_path, decompress):
    session = session_double("libvirt")
    session.compress_snapshots_memory.return_value = (2, 2, [])
    mgr = make_bare_manager({"project": "demo", "clusters": {"c1": {
        "workdir": str(tmp_path / "c1"),
        "vms": {"node01": {}, "node02": {}}}}}, session=session)

    mgr.storage_compress_snapshots(types.SimpleNamespace(
        vms="all", cluster=None, level=9, decompress=decompress))

    assert session.compress_snapshots_memory.call_args_list == [
        call(vm, level=9, decompress=decompress) for vm in VMS]
    done = "decompressed" if decompress else "compressed"
    said = [str(args[0]) for args, _kwargs in mgr.logger.status.call_args_list]
    assert [line for line in said if "snapshot memory file(s)" in line] == [
        f"{done} 2/2 snapshot memory file(s) for {vm}" for vm in VMS]
