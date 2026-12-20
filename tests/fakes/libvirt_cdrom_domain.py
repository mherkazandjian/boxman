"""
One libvirt domain and its CD-ROM drives as ``virsh`` shows them
(:class:`FakeDomain`), and the helpers that route boxman's virsh calls to it.

It answers the way libvirt 10.0 answered on the test runner. Written for
``test_cdrom_running_vm.py`` (#222), which says what was captured and how;
``test_install_only_media.py`` builds its ``InstallDomain`` on it.
"""

from __future__ import annotations

import json
from unittest.mock import patch
from xml.etree import ElementTree as ET

from boxman.providers.libvirt.commands import VirshCommand
from boxman.providers.libvirt.vm_differ import VMStateDiffer

Q35 = 'pc-q35-noble'
I440FX = 'pc-i440fx-noble'

VM = 'bprj__demo__bprj_c1_vm01'
BOOT = '/wd/c1/vm01.qcow2'


class Result:
    """What ``VirshCommand.execute`` returns."""

    def __init__(self, stdout: str = '', stderr: str = '', code: int = 0):
        self.stdout, self.stderr, self.return_code = stdout, stderr, code
        self.ok = code == 0
        self.failed = not self.ok


def _refused(action: str, xml_path: str, reason: str) -> Result:
    return Result(code=1, stderr=(
        f"error: Failed to {action} device from {xml_path}\nerror: {reason}\n"))


class FakeDomain:
    """
    One libvirt domain as ``virsh`` shows it: a live definition while the
    domain is active, and the persistent one it starts from.

    The answers are libvirt 10.0's on the runner, captured with the device
    XML boxman generates against throwaway q35 and i440fx domains:

    * ``attach-device``: ``--config`` adds the drive to the persistent
      definition only, and is refused for a target it holds already; any
      live scope on an active domain is refused for an IDE or SATA cdrom,
      and nothing changes.
    * ``detach-device``: ``--config`` removes the drive from the persistent
      definition only; any live scope on an active domain is refused for an
      IDE or SATA cdrom, and nothing changes.
    * ``change-media``: with ``--config`` virsh looks the drive up in the
      persistent definition, otherwise in the live one; ``--live`` fails
      for a drive the live definition lacks.
    * ``update-device`` of a cdrom: the drive is looked up by target in
      each definition the scope reaches, and the persistent definition is
      saved only once the live change worked; the driver type of each is
      kept in :attr:`driver_types`. ``dumpxml`` lists the cdroms of the
      definition it reports, each on a raw image.
    * a start boots the persistent definition, which is the live one from
      then on. ``list --with-managed-save``, which a start asks first
      (#275), lists nothing: this domain never holds a managed save.
    * *refuse* maps ``attach-device`` or ``detach-device`` to the reason
      libvirt gives for refusing a change that reaches the persistent
      definition: refused whole, before anything else, and nothing changes.

    A call it does not model fails the test. Every call is recorded in
    :attr:`calls`.
    """

    def __init__(self, machine: str = Q35, state: str = 'running',
                 cdroms: dict[str, str | None] | None = None,
                 live_cdroms: dict[str, str | None] | None = None,
                 refuse: dict[str, str] | None = None):
        self.machine = machine
        self.state = state
        #: target -> (device, bus, source); source None for an empty drive
        self.persistent = self._devices(cdroms or {})
        self.live = (dict(self.persistent) if live_cdroms is None
                     else self._devices(live_cdroms))
        self.refuse = refuse or {}
        self.calls: list[tuple] = []
        #: a qcow2 overlay a source is -> the raw image under it (#273): the
        #: live definition records that chain, the persistent one none
        self.overlays: dict[str, str] = {}

    def _devices(self, cdroms):
        bus = 'sata' if self.machine == Q35 else 'ide'
        return {'vda': ('disk', 'virtio', BOOT),
                **{t: ('cdrom', bus, s) for t, s in cdroms.items()}}

    @property
    def active(self) -> bool:
        return self.state in ('running', 'paused')

    def view(self, inactive: bool = False) -> dict:
        """The definition ``virsh`` reports: without ``--inactive``, the
        live one of an active domain; otherwise the persistent one."""
        return self.live if (self.active and not inactive) else self.persistent

    def cdroms(self, inactive: bool = False) -> dict[str, str | None]:
        return {t: s for t, (device, _bus, s) in self.view(inactive).items()
                if device == 'cdrom'}

    def restart(self) -> None:
        """A cold boot: the persistent definition becomes the live one."""
        self.state = 'running'
        self.live = dict(self.persistent)

    def calls_of(self, command: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == command]

    # --- virsh ----------------------------------------------------------

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'list' and '--with-managed-save' in args:
            return Result(stdout='\n')
        handler = getattr(self, '_' + args[0].replace('-', '_'), None)
        if handler is None or args[1] != VM:
            raise AssertionError(f'virsh call not modelled: {args!r}')
        return handler(*args[2:], **kwargs)

    def _scope(self, flags) -> set:
        """What a device command's flags reach (virsh's --persistent,
        --config, --live, or none for the current state)."""
        if '--persistent' in flags:
            return {'config', 'live'} if self.active else {'config'}
        scope = {name for name in ('config', 'live') if f'--{name}' in flags}
        if not scope:
            scope = {'live'} if self.active else {'config'}
        if 'live' in scope and not self.active:
            raise AssertionError('--live on an inactive domain: not modelled')
        return scope

    def _domstate(self, **_kwargs):
        return Result(stdout=f'{self.state}\n\n')

    def _domblklist(self, *flags, **_kwargs):
        assert '--details' in flags
        rows = ''.join(
            f' file   {device:<8} {target:<8} {source or "-"}\n'
            for target, (device, _bus, source) in
            self.view('--inactive' in flags).items())
        return Result(stdout=(' Type   Device   Target   Source\n'
                              + '-' * 60 + '\n' + rows + '\n'))

    def _dumpxml(self, *flags, **_kwargs):
        live = self.active and '--inactive' not in flags

        def image(source):
            if source not in self.overlays:
                return "<driver name='qemu' type='raw'/>" + (
                    f"<source file='{source}'/>" if source else '')
            chain = (f"<backingStore type='file'><format type='raw'/>"
                     f"<source file='{self.overlays[source]}'/><backingStore/>"
                     f"</backingStore>") if live else ''
            return (f"<driver name='qemu' type='qcow2'/>"
                    f"<source file='{source}'/>{chain}")
        cdroms = ''.join(
            f"<disk type='file' device='cdrom'>{image(source)}"
            f"<target dev='{target}' bus='{bus}'/><readonly/></disk>"
            for target, (device, bus, source) in
            self.view('--inactive' in flags).items() if device == 'cdrom')
        return Result(stdout=(
            f"<domain type='kvm'><name>{VM}</name>"
            "<memory unit='KiB'>1048576</memory>"
            "<currentMemory unit='KiB'>1048576</currentMemory>"
            "<vcpu placement='static'>1</vcpu>"
            f"<os><type arch='x86_64' machine='{self.machine}'>hvm</type></os>"
            f"<devices>{cdroms}<memballoon model='virtio'/></devices>"
            "</domain>"))

    def _domblkinfo(self, target, **_kwargs):
        return Result(stdout=(
            'Capacity:       10737418240\nAllocation:     1048576\n'
            'Physical:       1048576\n'))

    def _metadata(self, **_kwargs):
        return Result(code=1, stderr=(
            'error: metadata not found: Requested metadata element is not '
            'present\n'))

    def _attach_device(self, xml_path, *flags, **_kwargs):
        disk = ET.parse(xml_path).getroot()
        target = disk.find('target').get('dev')
        bus = disk.find('target').get('bus')
        source = disk.find('source').get('file')
        scope = self._scope(flags)
        if 'config' in scope and 'attach-device' in self.refuse:
            return _refused('attach', xml_path, self.refuse['attach-device'])
        if 'config' in scope and target in self.persistent:
            return _refused('attach', xml_path, (
                f'Requested operation is not valid: target {target} '
                f'already exists'))
        if 'live' in scope:
            if bus in ('ide', 'sata'):
                return _refused('attach', xml_path, (
                    f"Operation not supported: disk bus '{bus}' cannot be "
                    f"hotplugged."))
            raise AssertionError(f'a live attach on {bus}: not modelled')
        self.persistent[target] = ('cdrom', bus, source)
        return Result(stdout='Device attached successfully\n\n')

    def _detach_device(self, xml_path, *flags, **_kwargs):
        target = ET.parse(xml_path).getroot().find('target').get('dev')
        scope = self._scope(flags)
        if 'config' in scope and 'detach-device' in self.refuse:
            return _refused('detach', xml_path, self.refuse['detach-device'])
        if 'config' in scope and target not in self.persistent:
            raise AssertionError('detaching an absent drive: not modelled')
        if 'live' in scope:
            device, bus, _source = self.live.get(target, (None, None, None))
            if device == 'cdrom' and bus in ('ide', 'sata'):
                return _refused('detach', xml_path, (
                    "Operation not supported: disk device type 'cdrom' "
                    "cannot be detached"))
            raise AssertionError(f'a live detach of {target}: not modelled')
        del self.persistent[target]
        return Result(stdout='Device detached successfully\n\n')

    def _change_media(self, target, source, *flags, **_kwargs):
        if '--live' in flags and not self.active:
            raise AssertionError('--live on an inactive domain: not modelled')
        live = '--live' in flags or (
            '--config' not in flags and self.active)
        config = '--config' in flags or not self.active
        looked_up = self.persistent if '--config' in flags else self.view()
        if looked_up.get(target, ('',))[0] != 'cdrom':
            return Result(code=1, stderr=(
                f'error: No disk found whose source path or target is '
                f'{target}\n'))
        if live and target not in self.live:
            return Result(code=1, stderr=(
                'error: Failed to complete action update on media\n'
                f"error: internal error: disk '{target}' not found\n"))
        if config:
            device, bus, _old = self.persistent[target]
            self.persistent[target] = (device, bus, source)
        if live:
            device, bus, _old = self.live[target]
            self.live[target] = (device, bus, source)
        return Result(stdout='Successfully updated media.\n')

    def qemu_img(self, command, *_args, **_kwargs):
        """``qemu-img info --backing-chain`` of an overlay in
        :attr:`overlays`."""
        path = command.split()[-1].strip("'")
        if path not in self.overlays:
            return Result(code=1, stderr=f"Could not open '{path}'")
        return Result(stdout=json.dumps([
            {'filename': path, 'format': 'qcow2'},
            {'filename': self.overlays[path], 'format': 'raw'}]))

    def _update_device(self, xml_path, *flags, **_kwargs):
        """libvirt's ``virDomainUpdateDeviceFlags`` for a cdrom: the drive is
        looked up by target in each definition the scope reaches, and the
        persistent one is saved only once the live change has worked."""
        disk = ET.parse(xml_path).getroot()
        target = disk.find('target').get('dev')
        source = disk.find('source').get('file')
        #: the driver type each update put the media behind
        self.driver_types = getattr(self, 'driver_types', [])
        self.driver_types.append(disk.find('driver').get('type'))
        scope = self._scope(flags)
        if 'config' in scope and self.persistent.get(
                target, ('',))[0] != 'cdrom':
            return _refused('update', xml_path, (
                f'operation failed: target {target} doesn\'t exist.'))
        if 'live' in scope and target not in self.live:
            return _refused('update', xml_path, (
                f"internal error: disk '{target}' not found"))
        for definition in ((self.persistent,) if scope == {'config'}
                           else (self.live,) if scope == {'live'}
                           else (self.persistent, self.live)):
            device, bus, _old = definition[target]
            definition[target] = (device, bus, source)
        return Result(stdout='Device updated successfully\n\n')

    def _shutdown(self, **_kwargs):
        self.state = 'shut off'
        return Result(stdout=f"Domain '{VM}' is being shutdown\n\n")

    def _start(self, **_kwargs):
        self.restart()
        return Result(stdout=f"Domain '{VM}' started\n\n")


def _virsh(domain: FakeDomain):
    """Route every virsh call boxman makes to *domain*."""
    return patch.object(VirshCommand, 'execute', side_effect=domain)


def _diff(domain: FakeDomain, desired: list[dict]) -> dict:
    with _virsh(domain):
        return VMStateDiffer(
            provider_config={'use_sudo': False}).diff_vm(
                domain_name=VM, desired_cpus=None, desired_memory_mb=None,
                desired_disks=None, workdir='/wd/c1', disk_prefix=VM,
                desired_cdroms=desired)
