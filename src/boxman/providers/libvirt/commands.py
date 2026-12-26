import os
import shlex
from typing import Any

import invoke

from boxman import log
from boxman.exceptions import ConfigError, ProvisionError
from boxman.runtime import RUNTIMES
from boxman.runtime.docker_compose import docker_exec_wrap
from boxman.utils.shell import ENGLISH
from boxman.utils.shell import run as _shell_run

from . import read_cache


class LibVirtCommandBase:
    """
    Base class for executing libvirt-related commands.

    This class provides a foundation for all libvirt commands like virsh,
    virt-install, virt-clone, etc. It handles configuration, command execution,
    and error management.
    """

    #: Commands that never need root in boxman's file model. Deleting a file
    #: only requires write permission on its parent dir (boxman-owned), so
    #: ``rm`` must not be sudo-wrapped — otherwise a host whose sudoers lacks a
    #: passwordless ``rm`` rule would fail cleanup silently. Overridable per
    #: command via ``force_sudo_commands``.
    _NEVER_SUDO_COMMANDS: frozenset = frozenset({'rm'})

    #: str: the tool a subclass runs, by the name it goes by in
    #: ``force_sudo_commands`` and ``sudo_skip_commands`` whatever its
    #: ``*_cmd`` is set to (``/bin/python3 /usr/bin/virt-install`` is still
    #: ``virt-install``). Empty for the base, which has no tool of its own.
    _binary = ''

    def __init__(self,
                 override_config_use_sudo: bool | None = None,
                 provider_config: dict[str, Any] | None = None):
        """
        Initialize a Command with provider configuration.

        Args:
            override_config_use_sudo: Whether to override the use_sudo setting with a custom value
            provider_config: Dictionary containing provider-specific configuration
                            such as credentials, paths, etc.
        """
        #: Dict[str, Any]: Configuration for the libvirt provider
        self.provider_config = provider_config or {}

        #: bool: Whether to use sudo for commands
        self.use_sudo = self.provider_config.get('use_sudo', False)

        #: bool: Whether to show command output
        self.verbose = self.provider_config.get('verbose', False)

        #: logging.Logger: Logger instance
        self.logger = log

        #: str: Command executable path
        self.command_path = None

        #: str: The runtime environment ('local', 'docker-compose', etc.)
        self.runtime = self.provider_config.get('runtime', 'local')

        #: str | None: The docker-compose container name for remote
        #: execution. No default: under a docker-compose runtime a missing
        #: container name is a hard error (see _wrap_for_runtime), not a
        #: silent fall-back that would exec into the wrong container.
        self.runtime_container = self.provider_config.get('runtime_container')

        #: List[str]: Commands that should never get sudo prepended
        self.sudo_skip_commands: list[str] = self.provider_config.get(
            'sudo_skip_commands', [])

        #: List[str]: Commands that should always get sudo prepended
        self.force_sudo_commands: list[str] = self.provider_config.get(
            'force_sudo_commands', [])

        # override use_sudo if provided
        if override_config_use_sudo is not None:
            self.use_sudo = override_config_use_sudo

    def build_command(self, *args, **kwargs) -> str:
        """
        Build a complete command string with options.

        Every positional argument and every keyword VALUE is passed through
        :func:`shlex.quote`, so callers must pass raw values — pre-quoted
        values would end up quoted twice. (``shlex.quote`` is a no-op for
        values that need no quoting, e.g. ``--size=50M``.) Callers that need
        actual shell constructs (pipes, redirects, ``&&``) must use
        :meth:`execute_shell` instead — that path is intentionally NOT
        quoted.

        Args:
            *args: Positional arguments for the command
            **kwargs: Keyword arguments that will be converted to command options

        Returns:
            Complete command string ready for execution
        """
        # Add the tool's path
        return self._build(
            [self.command_path] if self.command_path else [], args, kwargs)

    def _build(self, tool: list[str], args: tuple, kwargs: dict) -> str:
        """*tool*, written as it is given, then *args* and *kwargs* as
        :meth:`build_command` renders them, after ``sudo`` where the
        command takes one (:meth:`_tool_needs_sudo`)."""
        command_parts = list(tool)

        # Add positional arguments
        command_parts.extend([shlex.quote(str(arg)) for arg in args])

        # Add keyword arguments as options
        for key, value in kwargs.items():
            if value is True:
                command_parts.append(f"--{key.replace('_', '-')}")
            elif value is False or value is None:
                # Skip False or None values
                continue
            else:
                command_parts.append(
                    f"--{key.replace('_', '-')}={shlex.quote(str(value))}")

        # The prefix, by the resolution order a shell command's is decided
        # by. It was ``use_sudo`` alone, so neither per-command list reached
        # virsh, virt-install, virt-clone or virt-sysprep: with
        # ``use_sudo: false``, ``force_sudo_commands: [virt-sysprep]`` ran
        # virt-sysprep as the user all the same
        if self._tool_needs_sudo(" ".join(command_parts)):
            command_parts.insert(0, "sudo")

        return " ".join(command_parts)

    def execute(self, *args,
                hide: bool = True,
                warn: bool = False,
                timeout: int | None = None,
                **kwargs) -> invoke.runners.Result:
        """
        Execute a command.

        Args:
            *args: Positional arguments for the command
            hide: Whether to hide command output
            warn: Whether to warn instead of raising exceptions
            timeout: Optional wall-clock limit passed to the command runner;
                     this controls execution and is not rendered as a CLI flag
            **kwargs: Keyword arguments to be passed as command options

        Returns:
            Result of the command execution

        Raises:
            RuntimeError: If the command fails and warn is False

        Within an operation that keeps its reads (:func:`read_cache.keeping`),
        a read of a domain's snapshots or persistent definition may be
        answered from the same read made earlier, while nothing else has run
        since; any command that is not a read drops those
        (:mod:`.read_cache`).
        """
        command = self.build_command(*args, **kwargs)
        command = self._wrap_for_runtime(command)
        what = self._read_kind(args, kwargs)
        if what == read_cache.KEPT and not hide:
            what = read_cache.READ      # shown as it runs: run it
        return read_cache.through(
            command, what,
            lambda: self._execute_built(command, hide, warn, timeout))

    def _read_kind(self, args: tuple, kwargs: dict) -> str:
        """What running *args* through :meth:`execute` is, to
        :mod:`.read_cache`: here a command of another tool, which may change
        anything."""
        return read_cache.CHANGE

    #: How :meth:`execute` words the line it logs when verbose, a failed exit
    #: and an error of the runner; :meth:`execute_shell` has its own three.
    _EXECUTE_WORDING = ("executing", "Command failed", "Error executing command")
    _SHELL_WORDING = ("Executing shell command", "Shell command failed",
                      "Error executing shell command")

    def _execute_built(self, command: str, hide: bool, warn: bool,
                       timeout: int | None,
                       wording: tuple[str, str, str] = _EXECUTE_WORDING,
                       ) -> invoke.runners.Result:
        """:meth:`execute` of *command*, built and wrapped for the
        runtime; :meth:`execute_shell` runs its own through here too, in
        its own *wording*."""
        announced, failed, errored = wording
        if self.verbose:
            self.logger.info(f"{announced}: {command}")

        try:
            run_kwargs: dict[str, Any] = {'hide': hide, 'warn': warn}
            if timeout is not None:
                run_kwargs['timeout'] = timeout
            result = _shell_run(command, **run_kwargs)

            if not result.ok and not warn:
                error_message = (
                    f"{failed}: {command}\n"
                    f"Exit code: {result.return_code}\n"
                    f"Stdout: {result.stdout}\n"
                    f"Stderr: {result.stderr}"
                )
                self.logger.error(error_message)
                raise RuntimeError(error_message)

            return result
        except invoke.exceptions.UnexpectedExit as exc:
            if not warn:
                error_message = (
                    f"{errored}: {exc}\n"
                    f"Command: {command}\n"
                    f"Exit code: {exc.result.return_code}\n"
                    f"Stdout: {exc.result.stdout}\n"
                    f"Stderr: {exc.result.stderr}"
                )
                self.logger.error(error_message)
                raise RuntimeError(error_message) from exc
            return exc.result

    def sudo_prefix(self, command: str) -> str:
        """
        The prefix :meth:`execute_shell` would give *command* on its own.

        A caller that batches several commands into one shell string has to
        ask per command. ``execute_shell`` sees only the whole string and
        prefixes at most its first word, so everything after an ``&&``
        inherits whatever privilege the first command happened to need; and
        a ``sudo `` written by hand skips the policy below entirely,
        including ``sudo_skip_commands``. Both were live defects in the
        overlay backup's copy/rename chains.

        Args:
            command: one command string, not a chain.

        Returns:
            str: ``"sudo "`` or ``""`` — concatenate it onto *command*.
        """
        if command.startswith("sudo "):
            return ""
        return "sudo " if self._should_use_sudo_for_command(command) else ""

    def _should_use_sudo_for_command(self, command: str) -> bool:
        """
        Decide whether *command* should be run with sudo.

        Resolution order (first match wins):
        1. ``force_sudo_commands`` — always sudo regardless of ``use_sudo``
        2. ``rm`` — never sudo: unlinking a file needs write permission on the
           (boxman-owned) parent directory, not root. Prepending a sudo that
           may require an interactive password would only make cleanup fail
           silently and leak overlay/.preserve files.
        3. ``sudo_skip_commands`` — never sudo regardless of ``use_sudo``
        4. Fall back to the global ``use_sudo`` flag.

        Matching is done against the basename of the first token in the
        command string (e.g. ``/usr/bin/qemu-img resize …`` matches
        ``qemu-img``).
        """
        return self._sudo_for_names([self._command_name(command)])

    @staticmethod
    def _command_name(command: str) -> str:
        """The name *command* goes by in the per-command lists: the basename
        of its first token."""
        first_token = command.split()[0] if command.strip() else ''
        return os.path.basename(first_token)

    def _sudo_for_names(self, names: list[str]) -> bool:
        """The resolution order of :meth:`_should_use_sudo_for_command`, for
        a command that goes by any of *names*."""
        if any(name in self.force_sudo_commands for name in names):
            return True
        if any(name in self._NEVER_SUDO_COMMANDS
               or name in self.sudo_skip_commands for name in names):
            return False
        return self.use_sudo

    def _tool_needs_sudo(self, command: str) -> bool:
        """
        Whether *command*, which this object's own tool is at the head of,
        is run with ``sudo``: the resolution order of
        :meth:`_should_use_sudo_for_command`.

        The command goes by the basename of its first token, as a shell
        command does, and by the tool's own name as well (:attr:`_binary`).
        With ``virt_install_cmd: /bin/python3 /usr/bin/virt-install`` the
        first token is ``python3``, and ``virt-install`` is the name a list
        gives it.
        """
        names = [self._command_name(command)]
        if self._binary:
            names.append(self._binary)
        return self._sudo_for_names(names)

    def tool_needs_sudo(self) -> bool:
        """
        Whether this object's tool is run with ``sudo``: what
        :meth:`build_command` decides, for a caller that writes the tool's
        command, and so its ``sudo``, itself (virt-install's, which takes
        ``--disk`` twice).
        """
        return self._tool_needs_sudo(self.command_path or '')

    def _runs_as_root(self) -> bool:
        """
        Whether a shell command issued here executes as root *where it runs*,
        before any ``sudo`` prefix.

        Under the docker-compose runtime every command is wrapped as
        ``docker exec --user root`` (:func:`docker_exec_wrap`), so the
        executing identity is root inside the container whatever the boxman
        process on the host is. Under the local runtime it is the boxman
        process itself. The host euid must therefore never decide a
        docker-runtime command: it would prefix ``sudo`` inside a container
        that is already root and may not even ship a ``sudo`` binary.

        Which it is, is the runtime's own to say
        (:attr:`boxman.runtime.RuntimeBase.runs_as_root`). The provider
        config carries the runtime's name, never an alias; a name no
        runtime goes by is treated as this host.
        """
        runtime = RUNTIMES.get(self.runtime)
        if runtime is not None and runtime.runs_as_root:
            return True
        return os.geteuid() == 0

    def _privileged_needs_sudo(self, command: str) -> bool:
        """
        Decide the ``sudo`` prefix for a command that needs root wherever it
        runs (``iptables``, ``ip link set``, sysctl writes).

        Resolution order (first match wins):
        1. ``force_sudo_commands`` — always sudo
        2. ``sudo_skip_commands`` — never sudo: the operator's statement that
           this command needs no prefix here, e.g. because the process was
           granted the capability directly, which boxman cannot detect
        3. otherwise, sudo unless the execution context is already root
           (:meth:`_runs_as_root`)

        The global ``use_sudo`` flag is deliberately absent from the list. It
        describes *virsh*, and ``false`` is the correct setting for a
        libvirt-group user whose ``iptables`` nonetheless needs
        ``CAP_NET_ADMIN`` (#181).
        """
        first_token = command.split()[0] if command.strip() else ''
        cmd_name = os.path.basename(first_token)

        if cmd_name in self.force_sudo_commands:
            return True
        if cmd_name in self.sudo_skip_commands:
            return False
        return not self._runs_as_root()

    @read_cache.changes
    def execute_shell(self, command: str, hide: bool = True, warn: bool = False,
                      force_sudo: bool = False,
                      privileged: bool = False) -> invoke.runners.Result:
        """
        Execute a raw shell command.

        This is useful for running commands that aren't directly related to the primary command tool,
        such as iptables, sysctl, etc.

        Args:
            command: The full shell command to execute
            hide: Whether to hide command output
            warn: Whether to warn instead of raising exceptions
            force_sudo: When True, prepend sudo regardless of sudo_skip_commands
                        (still requires use_sudo to be True)
            privileged: The command needs root *wherever it runs*. The prefix
                        is then decided by :meth:`_privileged_needs_sudo` from
                        the execution context, and ``use_sudo`` is not
                        consulted — that flag answers whether **virsh** needs
                        sudo, which is a different question (#181).

        Returns:
            Result of the command execution

        Raises:
            RuntimeError: If the command fails and warn is False
        """
        # add sudo if needed (respects force_sudo_commands / sudo_skip_commands)
        if not command.startswith("sudo "):
            if privileged:
                if self._privileged_needs_sudo(command):
                    command = f"sudo {command}"
            elif force_sudo and self.use_sudo:
                command = f"sudo {command}"
            else:
                command = self.sudo_prefix(command) + command

        # wrap for runtime environment
        command = self._wrap_for_runtime(command)

        return self._execute_built(command, hide, warn, None,
                                   wording=self._SHELL_WORDING)

    def _wrap_for_runtime(self, command: str) -> str:
        """
        Wrap a command string for execution in the configured runtime environment.

        For 'local' runtime, the command is returned unchanged.
        For 'docker-compose' runtime, the command is wrapped in a
        ``docker exec`` invocation targeting the runtime container.

        Args:
            command: The command string to wrap

        Returns:
            The (possibly wrapped) command string
        """
        if self.runtime == 'local':
            return command
        elif self.runtime == 'docker-compose':
            if not self.runtime_container:
                # No silent fall-back to a guessed container name: exec'ing
                # into the wrong container is worse than failing loudly. The
                # manager is responsible for injecting 'runtime_container'
                # (via the runtime's inject_into_provider_config) before
                # provider commands run.
                raise ConfigError(
                    "runtime is 'docker-compose' but no 'runtime_container' "
                    "was injected into the provider config — cannot wrap "
                    f"command for execution: {command}")
            return docker_exec_wrap(command, self.runtime_container)
        else:
            raise ValueError(f"unsupported runtime: {self.runtime}")


class VirshCommand(LibVirtCommandBase):
    """
    Class for executing virsh commands for managing libvirt domains,
    networks, storage, etc.
    """

    _binary = 'virsh'

    def __init__(self, provider_config: dict[str, Any] | None = None):
        """
        Initialize a virsh command executor.

        Args:
            provider_config: Dictionary containing provider-specific configuration
        """
        super().__init__(provider_config=provider_config)

        #: str: Connection URI for libvirt
        self.uri = self.provider_config.get('uri', 'qemu:///system')

        #: str: the path to the virsh binary
        self.command_path = self.provider_config.get('virsh_cmd', 'virsh')

    def build_command(self, cmd: str, *args, **kwargs) -> str:
        """
        Build a complete virsh command string with options.

        Positional arguments, keyword values, and the connection URI are
        quoted centrally via :func:`shlex.quote` (see
        :meth:`LibVirtCommandBase.build_command`) — callers must pass raw
        values, never pre-quoted ones.

        Args:
            cmd: The virsh subcommand to execute (like list, start, define, etc.)
            *args: Positional arguments for the command
            **kwargs: Keyword arguments that will be converted to command options

        Returns:
            Complete command string ready for execution

        The line starts with :data:`~boxman.utils.shell.ENGLISH`, before
        any ``sudo``, so that virsh answers in English on every host: boxman
        reads its states, labels and tables as English text, which a host
        with libvirt's translations installed turned into its own language
        (a shut-off VM was ``ausgeschaltet``, and read as not shut off).
        """
        return f"{ENGLISH} {self.shown(cmd, *args, **kwargs)}"

    def shown(self, cmd: str, *args, **kwargs) -> str:
        """
        :meth:`build_command`'s line without the locale it starts with: the
        command an operator copies from boxman's advice, who reads virsh in
        their own language.
        """
        # the virsh command with connection URI, then the actual virsh
        # subcommand
        return self._build(
            [f"{self.command_path} -c {shlex.quote(self.uri)}", cmd],
            args, kwargs)

    def _read_kind(self, args: tuple, kwargs: dict) -> str:
        """What ``virsh <args>`` is, to :mod:`.read_cache`
        (:func:`read_cache.kind`)."""
        if not args:
            return read_cache.CHANGE
        return read_cache.kind(args[0], args[1:], kwargs)

    def execute(self, cmd: str, *args, **kwargs) -> invoke.runners.Result:
        """
        Execute a virsh command.

        Args:
            cmd: The virsh subcommand to execute
            *args: Positional arguments for the command
            **kwargs: Keyword arguments to be passed as command options

        Returns:
            Result of the command execution
        """
        return super().execute(cmd, *args, **kwargs)


#: What virt-install cannot be given in a file path, by any option.
#: virtinst escapes each value it sets in the domain XML (``xml_escape``)
#: and libxml2 escapes it again, so ``/lab's/x.iso`` is defined as
#: ``/lab&apos;s/x.iso``, another file (virt-install 5.0.0 with libxml2
#: 2.9.13, through ``--disk path=`` and ``--cdrom`` alike; ``--print-xml``
#: shows it).
VIRT_INSTALL_UNPASSABLE = "&'\"<>"

#: What virt-install's own parser reads specially in a sub-option string
#: such as ``--disk path=…,device=cdrom``. It splits the string with
#: ``shlex`` in POSIX mode with ``,`` as the only separator (virtinst's
#: ``cli.parse_optstr_tuples``): a comma ends the value, and the rest is
#: read as further sub-options; a backslash escapes the next character
#: and is dropped. Doubling the comma does not escape it -- that is
#: QEMU's ``-drive`` syntax, and virt-install reads ``,,`` as one
#: separator. Single quotes do.
_VIRT_INSTALL_SUB_OPTION_SPECIAL = ",\\"


def virt_install_path(path: str, vm_name: str, sub_option: bool = True) -> str:
    """
    *path* as virt-install must be given it to read it back unchanged.

    As a sub-option value (``--disk path=<it>,…``) a path holding a comma
    or a backslash is single-quoted for virt-install's parser; with
    *sub_option* false it is a whole option value (``--cdrom=<it>``),
    which virt-install does not split, and is returned as it is. Quoting
    for the shell stays the caller's: this is what virt-install itself
    has to see.

    Raises:
        ProvisionError: *path* holds a character virt-install cannot be
            given (:data:`VIRT_INSTALL_UNPASSABLE`); raised before
            virt-install runs, naming *vm_name* and *path*.
    """
    held = [c for c in VIRT_INSTALL_UNPASSABLE if c in path]
    if held:
        raise ProvisionError(
            f"vm {vm_name}: virt-install cannot be given the path {path}: "
            f"it holds {' '.join(held)}, which virt-install writes into "
            f"the domain definition escaped twice (' becomes &apos;), so "
            f"the domain would name another file. Rename the file or "
            f"directory so that its path holds none of "
            f"{' '.join(VIRT_INSTALL_UNPASSABLE)}.")
    if sub_option and any(c in path for c in _VIRT_INSTALL_SUB_OPTION_SPECIAL):
        # inside single quotes shlex reads every character as itself, and
        # the path holds no single quote: that was refused above
        return f"'{path}'"
    return path


class _ConnectingCommand(LibVirtCommandBase):
    """
    A libvirt tool that is told its connection with ``--connect=<uri>``. A
    subclass names the provider config key that holds its binary, and the
    binary to use when that key is not set.
    """

    #: str: the provider config key holding the path to the binary
    _binary_key = ''

    #: str: the binary used when the provider config does not name one,
    #: which is also the tool's name in the per-command sudo lists
    _binary = ''

    def __init__(self, provider_config: dict[str, Any] | None = None):
        """
        Initialize the command executor.

        Args:
            provider_config: Dictionary containing provider-specific configuration
        """
        super().__init__(provider_config=provider_config)

        #: str: the path to the tool's binary
        self.command_path = self.provider_config.get(self._binary_key, self._binary)

        #: str: the connection URI for libvirt
        self.uri = self.provider_config.get('uri', 'qemu:///system')

    def build_command(self, *args, **kwargs) -> str:
        """
        Build a complete command string with options.

        Args:
            *args: Positional arguments for the command
            **kwargs: Keyword arguments that will be converted to command options

        Returns:
            Complete command string ready for execution
        """
        # add URI option if not already in kwargs
        if 'connect' not in kwargs:
            kwargs['connect'] = self.uri

        return super().build_command(*args, **kwargs)


class VirtInstallCommand(_ConnectingCommand):
    """
    Class for executing virt-install commands for creating new libvirt
    virtual machines.
    """

    _binary_key = 'virt_install_cmd'
    _binary = 'virt-install'


class VirtCloneCommand(_ConnectingCommand):
    """
    Class for executing virt-clone commands for cloning existing libvirt
    virtual machines.
    """

    _binary_key = 'virt_clone_cmd'
    _binary = 'virt-clone'


class VirtSysprepCommand(_ConnectingCommand):
    """Execute ``virt-sysprep`` against a domain on the configured URI."""

    TIMEOUT_KILL_GRACE = 10

    _binary_key = 'virt_sysprep_cmd'
    _binary = 'virt-sysprep'

    def build_command(self, *args,
                      execution_timeout: int | None = None,
                      **kwargs) -> str:
        """Build an optionally bounded command inside the active runtime.

        The generic runner timeout can only terminate the outer
        ``docker exec`` client. GNU ``timeout`` is therefore placed inside
        the runtime so a timed-out sanitizer cannot keep modifying the guest
        disk after Boxman continues. The outer runner deadline remains a
        final guard for a wedged runtime wrapper.
        """
        command = super().build_command(*args, **kwargs)

        if command.startswith("sudo "):
            # Sysprep is always non-interactive, even for direct callers that
            # do not request an execution timeout: whether the sudo is from
            # ``use_sudo`` or from ``force_sudo_commands``.
            command = f"sudo -n {command[len('sudo '):]}"

        if execution_timeout is None:
            return command
        if (isinstance(execution_timeout, bool)
                or not isinstance(execution_timeout, int)
                or execution_timeout < 1):
            raise ConfigError(
                "virt-sysprep execution_timeout must be a positive integer, "
                f"got {execution_timeout!r}")

        timeout_prefix = (
            "timeout --signal=TERM "
            f"--kill-after={self.TIMEOUT_KILL_GRACE}s "
            f"{execution_timeout}s")
        # Keep timeout outside sudo: allowing ``sudo timeout`` in a
        # command-specific NOPASSWD rule would permit arbitrary root commands.
        # GNU timeout's default process-group mode includes descendants.
        return f"{timeout_prefix} {command}"
