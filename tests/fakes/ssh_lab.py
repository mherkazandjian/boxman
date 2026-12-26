"""
:class:`Lab`: a bare manager with one cluster and a mocked session, for tests
that run the ssh flow for real.

Written for ``test_ssh_access.py`` (#223); ``test_windows_guests.py`` uses it
too.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from conftest import make_bare_manager
from fakes.sessions import session_double


def full(vm: str) -> str:
    """The libvirt name of *vm* in the test project."""
    return f"bprj__demo__bprj_cluster_1_{vm}"


class Lab:
    """
    A bare manager with one cluster and a mocked session.

    ``states`` is what the state query reports and ``addresses`` what the
    session gives a *running* VM -- one address, or a list of them, one per
    interface; a VM that is not running has no address, as with the real
    session.
    """

    def __init__(self, tmp_path, vms=("vm01", "vm02"), admin_pass="secret",
                 key_pair=True, app_config=None):
        cluster = {
            "workdir": str(tmp_path / "c1"),
            # what its VMs are cloned from: update's checks refuse a VM with
            # nothing to clone from, one already there included
            "base_image": "tpl",
            "admin_user": "admin",
            "admin_key_name": "id_ed25519_boxman",
            "ssh_config": "ssh_config",
            "vms": {vm: {"hostname": vm} for vm in vms},
        }
        if admin_pass is not None:
            cluster["admin_pass"] = admin_pass
        self.mgr = make_bare_manager({
            "project": "demo",
            "workspace": {"path": str(tmp_path)},
            "clusters": {"cluster_1": cluster},
        })
        # boxman.yml; its ssh.authorized_keys are the global keys
        self.mgr.app_config = app_config
        self.states = {full(vm): "running" for vm in vms}
        self.addresses: dict[str, str | list[str]] = {}
        self.session = session_double()
        self.session.get_vm_ip_addresses.side_effect = self._addresses_of
        self.mgr.provider = self.session
        self.mgr._docker_ssh_jump_stanza = lambda: None
        self.mgr._get_vm_states = lambda: dict(self.states)
        # sshpass, ssh-copy-id and the backoff between attempts stay out
        self.mgr._try_add_ssh_key = MagicMock(return_value=True)
        self.ssh_config = tmp_path / "ssh_config"
        if key_pair:
            (tmp_path / "id_ed25519_boxman").write_text("private\n")
            (tmp_path / "id_ed25519_boxman.pub").write_text(
                "ssh-ed25519 AAAA test\n")

    def _addresses_of(self, name):
        if self.states.get(name) != "running" or name not in self.addresses:
            return {}
        found = self.addresses[name]
        if isinstance(found, str):
            found = [found]
        return {f"vnet{i}": address for i, address in enumerate(found)}

    def asked_for_address(self, vm) -> int:
        return sum(1 for c in self.session.get_vm_ip_addresses.call_args_list
                   if c.args[0] == full(vm))

    def logged(self, level) -> list[str]:
        calls = getattr(self.mgr.logger, level).call_args_list
        return [c.args[0] for c in calls if c.args]

    def pushed(self) -> list[str]:
        return [c.kwargs["hostname"]
                for c in self.mgr._try_add_ssh_key.call_args_list]

    def block(self, alias: str) -> str | None:
        """The ssh_config block whose first Host alias is *alias*."""
        return _block_in(self.ssh_config, alias)


def _block_in(path, alias: str) -> str | None:
    """The block of the ssh_config at *path* whose first alias is *alias*.

    Lines end at LF and words at a space, as OpenSSH has them: splitlines()
    and split() would also break at U+2028, U+00A0 and the like, which a
    path or an alias may hold."""
    if not path.is_file():
        return None
    for chunk in path.read_text().split("\n\n\n"):
        lines = chunk.strip("\n").split("\n")
        if lines and lines[0].split(" ")[:2] == ["Host", alias]:
            return "\n".join(lines)
    return None
