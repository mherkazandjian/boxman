import os
import pwd
import re
import shlex
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from typing import Any, NoReturn

import invoke

from boxman import log
from boxman.exceptions import (
    CloneCleanupError,
    CloneSanitizerError,
    CloneSanitizerUnavailableError,
    ConfigError,
    ProvisionError,
)
from boxman.utils.hostnames import hostname_problem
from boxman.utils.shell import run as _shell_run

from .commands import VirshCommand, VirtCloneCommand, VirtSysprepCommand
from .disk_cleanup import entry_exists, file_identities, remove_if_unchanged
from .storage_pools import refresh_pools_holding
from .virsh_parse import listed_domain_names, parse_domiflist

# Internal hand-off used by the retry wrapper. Clone attempts run under log
# suppression so transient errors stay quiet; successful ``auto`` degradations
# are collected here as :class:`CloneDegradation` records, re-emitted after
# that suppression ends, and returned to the parent process so the run can
# close with a summary of every clone that kept its template's identity.
CLONE_DEGRADATIONS_KEY = '_boxman_clone_degradations'

# The same hand-off for a plain warning a *successful* pass produces -- an
# overridden clone_machine_id=off -- which would otherwise be logged inside
# that suppression and never seen.
CLONE_WARNINGS_KEY = '_boxman_clone_warnings'

# Internal hand-off from the manager: the name this clone's guest should carry
# -- its ``hostname:``, or its VM key when that is absent, the same fallback
# the ssh alias uses. Resolved there because the provider only ever sees the
# full libvirt domain name, never the key. ``None`` means there is no usable
# name, and the hostname property is left out of the pass.
CLONE_GUEST_HOSTNAME_KEY = '_boxman_guest_hostname'

#: What virt-sysprep prints when libguestfs may not open a disk:
#: ``virt-sysprep: error: libguestfs error: <disk>: Permission denied``.
_DISK_NOT_PERMITTED = re.compile(
    r"libguestfs error: (?P<disk>.+): Permission denied")

#: How the message for that begins, and how the closing summary names it.
_CANNOT_OPEN_THE_DISK = "cannot open the disk of vm"
UNREADABLE_DISK_REASON = (
    "virt-sysprep cannot open the clone's disk without sudo")

#: Every clone-identity property takes the same three policies with the same
#: meaning: ``auto`` degrades to a notice and continues, ``required`` fails
#: closed and discards the clone, ``off`` leaves the property alone.
IDENTITY_POLICIES = frozenset({'auto', 'required', 'off'})

#: Host key types generated for a clone, matching what ``ssh-keygen -A``
#: produces on current OpenSSH. ``dsa`` is deliberately absent: upstream
#: removed it, and a guest that still wanted one would not accept it anyway.
SSH_HOST_KEY_TYPES = ('rsa', 'ecdsa', 'ed25519')

#: Name of the staged archive that carries the clone's host keys into
#: ``/etc/ssh`` with root ownership.
SSH_HOST_KEY_ARCHIVE = 'ssh-host-keys.tar'

#: Name of the staged script that renames the clone in /etc/hostname,
#: /etc/hosts and cloud-init's config, run inside the guest before
#: ``--hostname``.
HOSTNAME_SCRIPT = 'boxman-clone-hostname.sh'

#: The cloud-init drop-in that script writes.
CLOUD_INIT_HOSTNAME_DROPIN = '/etc/cloud/cloud.cfg.d/99-boxman-hostname.cfg'

# Runs inside the guest (``virt-sysprep --run``), chrooted into its root. It
# is a guest-side script rather than ``--edit`` because ``--edit`` evaluates
# Perl on the *host* running virt-sysprep -- the bundled docker runtime has no
# perl -- and aborts the whole pass when the file it edits is missing, which
# every guest without cloud-init would trip. The only placeholders are the two
# names, which are validated hostnames: letters, digits, dots and hyphens.
#
# Every step that can fail makes the script exit non-zero, which fails the
# pass and lets the clone policy act -- ``required`` discards the clone,
# ``auto`` reports it -- instead of claiming a name it did not set. Files are
# rewritten through a scratch copy beside the real target (a symlinked
# /etc/hosts stays a link) and renamed into place, so a failure leaves the
# original intact rather than truncated.
#
# BOXMAN_GUEST_ROOT exists so the script can be exercised against a directory
# in the unit tests; inside the guest it is unset.
_HOSTNAME_SCRIPT = r'''#!/bin/sh
# Written by boxman when this VM was cloned from its template: give the clone
# its own name in /etc/hosts and /etc/hostname, and keep cloud-init from
# restoring the template's. Runs once, offline, before virt-sysprep's
# --hostname, which adds what a distro it knows keeps elsewhere.
root="${BOXMAN_GUEST_ROOT:-}"
new_fqdn='@NEW_FQDN@'
new_short='@NEW_SHORT@'
dropin='@DROPIN@'

fail() { echo "boxman hostname: $*" >&2; exit 1; }

# Replace FILE with what the command after it prints when given FILE: via a
# scratch copy in the target's own directory (metadata copied first, so mode
# and owner survive) and an atomic rename. A symlink is followed, not replaced;
# one that cannot be resolved fails, since renaming over it would replace the
# link and leave its real target stale.
replace() {
    file=$1; shift
    target=$file
    if [ -L "$file" ]; then
        target=$(readlink -f "$file") && [ -n "$target" ] ||
            fail "cannot resolve the symlink $file"
    fi
    tmp=$(mktemp "${target%/*}/.boxman-rewrite.XXXXXX") ||
        fail "cannot create a scratch file beside $target"
    if cp -p "$target" "$tmp" && "$@" "$target" > "$tmp" &&
            mv -f "$tmp" "$target"; then
        return 0
    fi
    rm -f "$tmp"
    fail "could not rewrite $target"
}

# the template's name, read before --hostname replaces it. A missing file
# means no name to replace; one that is there but cannot be read fails, or
# its name would silently survive on every line matched by name.
old=
if [ -e "$root/etc/hostname" ] || [ -L "$root/etc/hostname" ]; then
    first=$(head -n 1 "$root/etc/hostname") ||
        fail "cannot read $root/etc/hostname"
    old=$(printf '%s' "$first" | tr -d ' \t\r')
fi
old_short=${old%%.*}

# /etc/hosts: a loopback line that names the template -- or is 127.0.1.1,
# which Debian reserves for the machine's own name -- is a self-line, and
# every non-localhost name on it is the template's. cloud-init composes such
# a line from unrelated sources (its fqdn from the metadata's local-hostname,
# its short name from user-data), so they cannot be matched by name alone.
# Those names become the clone's; every other line is left exactly as it
# was, line ending included. If no loopback line names the clone afterwards,
# one is added.
HOSTS_AWK='
    function lc(s) { return tolower(s) }
    # 127/8, and every spelling of the IPv6 loopback: ::1, 0:0:0:0:0:0:0:1,
    # and with a dotted tail, ::0.0.0.1
    function is_loopback(a) {
        return a ~ /^127\./ || a ~ /^[0:]*:0*1$/ || a ~ /^[0:]*:(0+\.)(0+\.)(0+\.)0*1$/
    }
    function is_local(n,    l) {
        l = lc(n)
        return l ~ /^localhost/ || l ~ /^ip6-/
    }
    function is_old(n,    l) {
        if (skip) return 0
        l = lc(n)
        return l == lold || l == lolds || index(l, lolds ".") == 1
    }
    function add(n,    l) {
        l = lc(n)
        if (l in seen) return
        seen[l] = 1
        out = out " " n
    }
    BEGIN {
        lold = lc(old); lolds = lc(olds)
        # never rewrite localhost, whatever the template called itself
        skip = (lolds == "" || lolds ~ /^localhost/)
        have_new = 0
    }
    {
        orig = $0
        cr = sub(/\r$/, "")
        if ($0 ~ /^[ \t]*(#|$)/ || !is_loopback($1)) { print orig; next }
        n = 0; comment = ""
        split("", names)
        for (i = 2; i <= NF; i++) {
            if (substr($i, 1, 1) == "#") {
                comment = substr($0, index($0, "#")); break
            }
            names[++n] = $i
        }
        self = ($1 == "127.0.1.1")
        for (k = 1; k <= n; k++) if (is_old(names[k])) self = 1
        if (!self) {
            for (k = 1; k <= n; k++) if (lc(names[k]) == lc(ns)) have_new = 1
            print orig; next
        }
        out = $1; placed = 0
        split("", seen)
        for (k = 1; k <= n; k++) {
            if (is_local(names[k])) add(names[k])
            else if (!placed) { add(nf); add(ns); placed = 1 }
        }
        if (!placed) { add(nf); add(ns) }
        print out (comment == "" ? "" : " " comment) (cr ? "\r" : "")
        have_new = 1
    }
    END {
        if (!have_new) print "127.0.1.1 " (nf == ns ? ns : nf " " ns)
    }'

# cloud-init's module lists, minus update_etc_hosts, for the drop-in. Run by
# cloud-init's own interpreter, so PyYAML is there. The lists are resolved the
# way cloud-init does (util.read_conf_with_confd): the cloud.cfg.d files,
# highest-sorting name first, then cloud.cfg; the first file to set a key
# wins, and a list is taken whole. Only lists that name the module are
# written. When some file names it, whatever could keep the drop-in from
# winning is an error rather than a guess: a file that outranks it and names
# the module, a conf_d that moves the drop-in directory, a merge directive
# (merge_how / merge_type) that could append the module back, and a jinja
# template that sets a module list, which cannot be read before it renders.
#
# That interpreter is as old as the guest: EL7 runs cloud-init 19.4 on Python
# 2.7 with PyYAML 3.10. So this and VERIFY_PY keep to what both Pythons parse,
# and to the PyYAML API before 5.1 (no sort_keys: each list is dumped on its
# own, in the order of KEYS).
MODULES_PY='
from __future__ import print_function

import os
import re
import sys

import yaml

root, own = sys.argv[1], sys.argv[2]
etc = root + "/etc/cloud"
confd = etc + "/cloud.cfg.d"
KEYS = ("cloud_init_modules", "cloud_config_modules", "cloud_final_modules")


TEMPLATE = re.compile(r"##\s*template\s*:\s*jinja", re.IGNORECASE)


def load(path):
    """The file as a dict, and whether it is a jinja template."""
    with open(path) as handle:
        text = handle.read()
    templated = bool(TEMPLATE.match(text.split("\n", 1)[0]))
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        if templated:
            sys.exit("%s is a jinja template that cannot be read before it "
                     "renders" % path)
        raise
    return (data if isinstance(data, dict) else {}), templated


def module(entry):
    """The canonical name of a list entry, as cloud-init forms it."""
    if isinstance(entry, dict):
        entry = entry.get("name")
    elif isinstance(entry, list):
        entry = entry[0] if entry else None
    if not isinstance(entry, str):
        return None
    name = entry.replace("-", "_")
    if name.lower().endswith(".py"):
        name = name[:-3]
    name = name.strip()
    return name[3:] if name.startswith("cc_") else name


names = []
if os.path.isdir(confd):
    names = sorted((n for n in os.listdir(confd) if n.endswith(".cfg")
                    and os.path.isfile(os.path.join(confd, n))), reverse=True)
sources = [(n, os.path.join(confd, n)) for n in names if n != own]
if os.path.isfile(etc + "/cloud.cfg"):
    sources.append((None, etc + "/cloud.cfg"))
configs = []
for n, path in sources:
    cfg, templated = load(path)
    configs.append((n, path, cfg, templated))


def names_module(cfg):
    return any(isinstance(cfg.get(key), list)
               and any(module(e) == "update_etc_hosts" for e in cfg[key])
               for key in KEYS)


# a template can name the module in an expression, so it cannot be ruled out
for _n, path, cfg, templated in configs:
    if templated and any(key in cfg for key in KEYS):
        sys.exit("%s is a jinja template that sets a module list" % path)

if any(names_module(cfg) for _n, _p, cfg, _t in configs):
    for n, path, cfg, _t in configs:
        # a path in the guest is relative to its root
        if n is None and "conf_d" in cfg and os.path.normpath(
                str(cfg["conf_d"] or "").strip() or ".") != os.path.normpath(confd):
            sys.exit("%s sets conf_d to %r, so the drop-in would not be read"
                     % (path, cfg["conf_d"]))
        for directive in ("merge_how", "merge_type"):
            if directive in cfg:
                sys.exit("%s sets %s, which could append update_etc_hosts "
                         "back" % (path, directive))

lists = {}
for key in KEYS:
    for name, _path, cfg, _templated in configs:
        if key in cfg:
            break
    else:
        continue
    entries = cfg[key]
    if not isinstance(entries, list):
        continue
    kept = [e for e in entries if module(e) != "update_etc_hosts"]
    if len(kept) == len(entries):
        continue
    if name is not None and name > own:
        sys.exit("%s/%s sets %s after %s, so update_etc_hosts cannot be "
                 "dropped from it" % (confd, name, key, own))
    lists[key] = kept
if lists:
    print("# the module lists of cloud-init, without update_etc_hosts")
    for key in KEYS:
        if key in lists:
            sys.stdout.write(yaml.safe_dump({key: lists[key]},
                                            default_flow_style=False))
'

# Then the same question put to cloud-init itself, where its interpreter can
# import it (in a guest it always can): the effective module lists, read by
# its own loader with the drop-in in place, must not name the module.
VERIFY_PY='
import sys

try:
    from cloudinit import util
except ImportError:
    sys.exit(0)  # this interpreter cannot run cloud-init, nor rewrite /etc/hosts
cfg = util.read_conf_with_confd(sys.argv[1] + "/etc/cloud/cloud.cfg")
for key in ("cloud_init_modules", "cloud_config_modules", "cloud_final_modules"):
    for entry in cfg.get(key) or []:
        if isinstance(entry, dict):
            entry = entry.get("name")
        elif isinstance(entry, list):
            entry = entry[0] if entry else None
        if isinstance(entry, str) and "update_etc_hosts" in entry.replace("-", "_"):
            sys.exit("cloud-init still runs update_etc_hosts (%s)" % key)
'

if [ -f "$root/etc/hosts" ]; then
    replace "$root/etc/hosts" awk -v old="$old" -v olds="$old_short" \
        -v nf="$new_fqdn" -v ns="$new_short" "$HOSTS_AWK"
fi

# cloud-init, when the guest has it (sealed or not: harmless when disabled).
if [ -d "$root/etc/cloud" ]; then
    mkdir -p "$root/etc/cloud/cloud.cfg.d" ||
        fail "cannot create $root/etc/cloud/cloud.cfg.d"
    # values quoted: an unquoted `hostname: no` is YAML false, `123` an int
    {
        echo "# Written by boxman when this VM was cloned: its name is"
        echo "# $new_short, not its template's. preserve_hostname stops"
        echo "# cloud-init setting the name back from the template's data."
        echo "preserve_hostname: true"
        echo "hostname: '$new_short'"
        echo "fqdn: '$new_fqdn'"
    } > "$root@DROPIN@" || fail "cannot write $root@DROPIN@"
    # Every manage_etc_hosts mode -- true, template, localhost -- writes
    # /etc/hosts through update_etc_hosts, taking the name from the
    # template's user-data, which outranks any drop-in. So the module leaves
    # this clone's module lists; its /etc/hosts was set above. The lists go
    # in the drop-in, not cloud.cfg: that is a distro conffile, and editing
    # YAML by line is not safe. Without cloud-init installed there is nothing
    # to stop.
    ci=
    for candidate in "$root/usr/bin/cloud-init" "$root/bin/cloud-init" \
            "$root/usr/local/bin/cloud-init"; do
        if [ -f "$candidate" ]; then ci=$candidate; break; fi
    done
    if [ -n "$ci" ]; then
        IFS= read -r shebang < "$ci" || fail "cannot read $ci"
        case $shebang in
            '#!'*) ;;
            *) fail "cannot tell which interpreter runs $ci" ;;
        esac
        set -f
        # shellcheck disable=SC2086  # split into interpreter and its options
        set -- ${shebang#??}
        set +f
        [ $# -gt 0 ] && [ -x "$root$1" ] ||
            fail "cloud-init's interpreter ${1:-?} is missing"
        interpreter="$root$1"; shift
        "$interpreter" "$@" -c "$MODULES_PY" "$root" "${dropin##*/}" \
            >> "$root@DROPIN@" ||
            fail "cannot drop update_etc_hosts from cloud-init's module lists"
        "$interpreter" "$@" -c "$VERIFY_PY" "$root" ||
            fail "cloud-init would still rewrite /etc/hosts"
    fi
fi

# /etc/hostname, last, once everything above has held. Not left to
# --hostname, which follows this script: libguestfs writes that file only on
# Fedora, the RHEL family from 7, Debian and Ubuntu (older RHEL and SUSE get
# a file of their own), and on a distro it has no rule for -- Arch Linux --
# it warns, changes nothing, and virt-sysprep still exits 0. Written as
# --hostname writes it: the name as given, a dotted one being the fully
# qualified name.
new_name() { printf '%s\n' "$new_fqdn"; }
if [ -e "$root/etc/hostname" ] || [ -L "$root/etc/hostname" ]; then
    replace "$root/etc/hostname" new_name
else
    (umask 022 && new_name > "$root/etc/hostname") ||
        fail "cannot write $root/etc/hostname"
fi
exit 0
'''


def render_hostname_script(hostname: str) -> str:
    """The guest-side rename script for *hostname*, a validated name.

    A dotted *hostname* is the fully qualified name and its first label the
    short one; an undotted one is both.
    """
    problem = hostname_problem(hostname)
    if problem is not None:
        # the placeholders go into shell, awk and sed unquoted-in-effect; a
        # value that was never validated must not reach them
        raise ConfigError(f"refusing to write hostname {hostname!r}: {problem}")
    return (_HOSTNAME_SCRIPT
            .replace('@NEW_FQDN@', hostname)
            .replace('@NEW_SHORT@', hostname.split('.', 1)[0])
            .replace('@DROPIN@', CLOUD_INIT_HOSTNAME_DROPIN))


def _current_user() -> str:
    """The user boxman runs as, by name: ``uid <n>`` where it has none."""
    uid = os.geteuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def join_names(names) -> str:
    """``a``, ``a and b``, ``a, b and c`` -- for messages, not for parsing."""
    names = list(names)
    if len(names) < 2:
        return names[0] if names else 'nothing'
    return ', '.join(names[:-1]) + f" and {names[-1]}"


@dataclass(frozen=True)
class CloneDegradation:
    """One clone that may have kept identity from its template under ``auto``.

    "May": the pass is not atomic -- virt-sysprep can apply one change and then
    fail on the next -- so the properties listed are the ones at risk, not
    necessarily all ones that were kept.

    Crosses a process boundary: clones run in ``multiprocessing`` workers and
    these records travel back to the parent on ``_run_parallel``'s result
    queue, so every field is a plain picklable value.
    """

    #: str: the libvirt domain name of the clone
    vm: str

    #: tuple[str, ...]: readable names of the properties it may have kept
    properties: tuple[str, ...]

    #: tuple[str, ...]: the policies that allowed it, e.g.
    #: ``('clone_machine_id=auto',)``
    policies: tuple[str, ...]

    #: str: short classification of why the pass did not complete
    reason: str

    #: str: the underlying error text, kept for the full warning
    cause: str

    #: str: the interleaved warning, emitted where the clone happened
    message: str

    def summary_line(self) -> str:
        """One line for the closing summary: vm, properties and cause."""
        return (f"{self.vm}: may have kept its template's "
                f"{join_names(self.properties)} -- {self.reason} "
                f"({', '.join(self.policies)})")


@dataclass(frozen=True)
class IdentityProperty:
    """One guest identity property handled by the offline pass."""

    #: str: how the property reads in a message to the user
    name: str

    #: str: the per-vm config key carrying its policy
    config_key: str

    #: str: the resolved policy. Never ``off``: a disabled property is not
    #: part of a plan at all.
    policy: str


@dataclass
class IdentityPlan:
    """A single ``virt-sysprep`` pass assembled from the enabled properties.

    Boxman runs one pass rather than one per property because every
    invocation boots a libguestfs appliance and cloning is already the slow
    step. virt-sysprep applies its ``customize`` operation *last*, after
    every other operation, so a property that deletes files
    (``ssh-hostkeys``) and one that writes them (an ``--upload``) compose
    safely in the same pass.
    """

    #: list[IdentityProperty]: the properties this pass is responsible for
    properties: list[IdentityProperty] = field(default_factory=list)

    #: list[str]: ``--operations`` entries contributed by those properties
    operations: list[str] = field(default_factory=list)

    #: list[str]: customization arguments, as raw argv fragments
    customizations: list[str] = field(default_factory=list)

    #: list[str]: host-side temp directories to remove once the pass is done
    staging_dirs: list[str] = field(default_factory=list)

    #: bool: whether the pass carries customization flags. Known before they
    #: are staged, because it decides whether ``customize`` must be enabled.
    needs_customize: bool = False

    #: bool: whether fresh ssh host keys must be generated before the pass
    fresh_ssh_host_keys: bool = False

    #: str | None: the name to give the guest, when the pass sets one
    hostname: str | None = None

    @property
    def strictest_policy(self) -> str:
        """The policy a failure of this pass is judged against.

        One pass covers several properties whose policies are configured
        independently, so a failure resolves against the strictest of them:
        a single ``required`` property makes the whole pass fail closed.
        """
        return ('required'
                if any(prop.policy == 'required' for prop in self.properties)
                else 'auto')

    def describe(self) -> str:
        """The affected properties, as a readable list."""
        return join_names(prop.name for prop in self.properties)


class CloneVM:
    """
    Class to clone VMs in libvirt using virt-clone and virsh commands.
    """

    DEFAULT_SYSPREP_TIMEOUT = 300
    SYSPREP_RUNNER_GRACE = VirtSysprepCommand.TIMEOUT_KILL_GRACE + 5

    def __init__(self,
                src_vm_name: str,
                new_vm_name: str,
                info: dict[str, Any],
                workdir: str | None = None,
                provider_config: dict[str, Any] | None = None):
        """
        Initialize the VM cloning operation.

        Args:
            src_vm_name: Name of the source VM
            new_vm_name: Name of the new VM
            info: Dictionary containing VM configuration
            provider_config: Configuration for the libvirt provider
        """
        provider_config = provider_config or {}

        #: str: the name of the source vm
        self.src_vm_name = src_vm_name

        #: str: the name of the new vm
        self.new_vm_name = new_vm_name

        #: str: the path to the disk image
        self.new_image_path = os.path.expanduser(os.path.join(workdir, f'{new_vm_name}.qcow2'))

        #: the info of the vm
        self.info = info

        #: str: how a failure to reset the inherited machine ID is handled
        self.machine_id_policy = self._resolve_policy('clone_machine_id')

        #: str: how a failure to replace the inherited ssh host keys is
        #: handled
        self.ssh_host_keys_policy = self._resolve_policy(
            'clone_ssh_host_keys')

        #: str: how a failure to give the guest its own hostname is handled
        self.hostname_policy = self._resolve_policy('clone_hostname')

        #: str | None: the name the guest should carry, validated
        self.guest_hostname = self._resolve_guest_hostname()

        #: int: bounded libguestfs inspection time; avoids a wedged appliance
        #: blocking the parent process forever while it joins clone workers.
        self.sysprep_timeout = provider_config.get(
            'virt_sysprep_timeout', self.DEFAULT_SYSPREP_TIMEOUT)
        if (isinstance(self.sysprep_timeout, bool)
                or not isinstance(self.sysprep_timeout, int)
                or self.sysprep_timeout < 1):
            raise ConfigError(
                "provider.libvirt.virt_sysprep_timeout must be a positive "
                f"integer, got {self.sysprep_timeout!r}")

        #: VirtCloneCommand: the command executor for virt-clone
        self.virt_clone = VirtCloneCommand(provider_config)

        #: VirtSysprepCommand: offline guest identity sanitizer
        self.virt_sysprep = VirtSysprepCommand(provider_config)

        #: VirshCommand: the command executor for virsh
        self.virsh = VirshCommand(provider_config)

        #: logging.Logger: the logger instance
        self.logger = log

    def create_clone(self) -> bool:
        """
        Clone a VM using virt-clone.

        Returns:
            True if successful, False otherwise
        """
        try:
            cmd_args = []
            cmd_kwargs = {
                'original': self.src_vm_name,
                'name': self.new_vm_name,
                'file': self.new_image_path,
                'auto_clone': True
            }

            self.logger.status(f"cloning the vm {self.src_vm_name} to {self.new_vm_name}")
            self.virt_clone.execute(*cmd_args, **cmd_kwargs)

            # virt-clone changes the libvirt UUID and NIC MAC, but copies
            # the guest filesystem verbatim -- machine ID and ssh host keys
            # included. Reset them offline while the clone is shut off.
            # ``auto`` preserves compatibility with opaque/encrypted/
            # unsupported appliances; ``required`` fails closed; ``off``
            # deliberately keeps the legacy clone behavior.
            self.apply_identity_policies()

            # after cloning, remove all inherited network interfaces if the machine has network
            # interfaces defined. .. todo:: do this later on when configuring network interfaces
            if 'network_adapters' in self.info:
                if not self.remove_network_interfaces():
                    self.logger.warning(
                        f"failed to remove network interfaces from the vm {self.new_vm_name}")

            return True
        except RuntimeError as exc:
            self.logger.error(f"Error cloning the vm: {exc}")
            return False

    def _resolve_policy(self, config_key: str) -> str:
        """Read and validate one ``auto|required|off`` policy key.

        ``off`` for an ``os: windows`` clone, whatever it says: every
        property the pass resets -- /etc/machine-id, /etc/ssh host keys,
        /etc/hostname -- is a Linux file, and a Windows clone gets its
        identity from ``sysprep /generalize`` in its template instead.
        ``required`` is refused before the clone (``validate_guest_os_config``).
        """
        policy = self.info.get(config_key, 'auto')
        if not isinstance(policy, str) or policy not in IDENTITY_POLICIES:
            choices = ', '.join(sorted(IDENTITY_POLICIES))
            raise ConfigError(
                f"{config_key} for vm '{self.new_vm_name}' must be one of "
                f"{choices}, got {policy!r}")
        if self.info.get('os') == 'windows':
            return 'off'
        return policy

    def _resolve_guest_hostname(self) -> str | None:
        """The validated name for this clone's guest, or None for none.

        The manager passes the resolved name under
        :data:`CLONE_GUEST_HOSTNAME_KEY`. A direct provider caller has no VM
        key to fall back on, so only an explicit ``hostname:`` counts there.
        """
        if CLONE_GUEST_HOSTNAME_KEY in self.info:
            hostname = self.info[CLONE_GUEST_HOSTNAME_KEY]
        else:
            hostname = self.info.get('hostname')
        if hostname is None:
            if self.hostname_policy == 'required':
                raise ConfigError(
                    f"clone_hostname=required for vm '{self.new_vm_name}', "
                    f"but it has no usable hostname; declare hostname:")
            return None
        problem = hostname_problem(hostname)
        if problem is not None:
            raise ConfigError(
                f"hostname for vm '{self.new_vm_name}' {problem}")
        return hostname

    def build_identity_plan(self) -> IdentityPlan:
        """Assemble the offline pass from the enabled identity policies.

        Pure: it decides *what* the pass must do without touching the host or
        the guest. Anything that has to be produced first -- fresh ssh host
        keys -- is only flagged here and materialized by
        :meth:`stage_identity_plan`.
        """
        plan = IdentityPlan()

        if self.machine_id_policy != 'off':
            plan.properties.append(IdentityProperty(
                'machine id', 'clone_machine_id', self.machine_id_policy))
            plan.operations.append('machine-id')

        if self.ssh_host_keys_policy != 'off':
            plan.properties.append(IdentityProperty(
                'ssh host keys', 'clone_ssh_host_keys',
                self.ssh_host_keys_policy))
            # virt-clone copies /etc/ssh/ssh_host_*_key verbatim, so without
            # this every clone of one template presents the template's host
            # keys: clients cannot tell two clones apart, and root on any one
            # clone holds the private host keys of all of them.
            plan.operations.append('ssh-hostkeys')
            plan.fresh_ssh_host_keys = True
            plan.needs_customize = True

        if self.hostname_policy != 'off' and self.guest_hostname:
            plan.properties.append(IdentityProperty(
                'hostname', 'clone_hostname', self.hostname_policy))
            # virt-clone copies /etc/hostname verbatim, so every clone booted
            # under its template's name: indistinguishable in logs, prompts
            # and monitoring, and wrong for anything keyed on the hostname.
            plan.hostname = self.guest_hostname
            plan.needs_customize = True

        if plan.needs_customize and self.machine_id_policy == 'off':
            # virt-sysprep's ``customize`` operation always writes a fresh
            # /etc/machine-id -- with no customization flags at all, and with
            # no way to switch it off. Enabling any customizing property
            # therefore overrides clone_machine_id=off. Warn rather than
            # raise: raising would break every existing config that sets
            # ``off`` the moment another property defaults to ``auto``.
            self._warn(
                f"vm {self.new_vm_name}: clone_machine_id=off cannot be "
                f"honoured while another clone identity property is enabled. "
                f"The offline pass they need runs virt-sysprep's 'customize' "
                f"operation, which always writes a fresh /etc/machine-id. "
                f"The clone gets a new machine id instead of the template's. "
                f"Set every clone_* identity policy to off to skip the pass "
                f"entirely.")

        return plan

    def _warn(self, message: str) -> None:
        """Warn through the retry wrapper's hand-off when there is one."""
        collected = self.info.get(CLONE_WARNINGS_KEY)
        if isinstance(collected, list):
            collected.append(message)
        else:
            self.logger.warning(message)

    def stage_identity_plan(self, plan: IdentityPlan) -> None:
        """Produce the host-side inputs the pass uploads into the guest."""
        if plan.fresh_ssh_host_keys:
            customizations, staging_dir = self.generate_ssh_host_keys()
            plan.customizations.extend(customizations)
            plan.staging_dirs.append(staging_dir)
        if plan.hostname:
            customizations, staging_dir = self.stage_hostname(plan.hostname)
            plan.customizations.extend(customizations)
            plan.staging_dirs.append(staging_dir)

    def stage_hostname(self, hostname: str) -> tuple[list[str], str]:
        """Stage the rename script and return the customizations that apply it.

        ``--run`` comes first on purpose: customizations apply in command-line
        order, and the script matches /etc/hosts lines by the template's name,
        read out of /etc/hostname, which ``--hostname`` would already have
        replaced. The script then writes the clone's name there itself, as its
        last step, because ``--hostname`` writes it only on Fedora, the RHEL
        family from 7, Debian and Ubuntu: on a distro libguestfs has no rule
        for, Arch Linux among them, it warns, changes nothing, and
        virt-sysprep exits 0. ``--hostname`` then adds, on the distros it
        knows, what they keep beyond /etc/hostname (/etc/machine-info,
        /etc/sysconfig/network, /etc/HOSTNAME). On Debian and Ubuntu it also
        renames /etc/hosts entries that carry the name it finds in
        /etc/hostname, which by then is the clone's own: the script's rule
        for /etc/hosts holds on every distro.
        """
        # rendered first: a ConfigError is not an operational failure, and
        # nothing is staged yet to clean up after it
        content = render_hostname_script(hostname)
        # only the host's disk fails operationally here; typed, it reaches
        # the clone policy (see generate_ssh_host_keys)
        try:
            staging_dir = tempfile.mkdtemp(
                prefix=f'boxman-hostname-{self.new_vm_name}-')
        except OSError as exc:
            raise CloneSanitizerError(
                f"could not create a staging directory for vm "
                f"{self.new_vm_name}'s rename script: {exc}") from exc
        try:
            script = os.path.join(staging_dir, HOSTNAME_SCRIPT)
            with open(script, 'w') as handle:
                handle.write(content)
            os.chmod(script, 0o755)
        except BaseException as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            if isinstance(exc, OSError):
                raise CloneSanitizerError(
                    f"could not write vm {self.new_vm_name}'s rename "
                    f"script: {exc}") from exc
            raise
        return ['--run', script, '--hostname', hostname], staging_dir

    def generate_ssh_host_keys(self) -> tuple[list[str], str]:
        """Generate a fresh set of ssh host keys for the clone, on the host.

        The keys are generated here and uploaded as plain files rather than
        produced inside the guest with ``--run-command 'ssh-keygen -A'``:
        virt-sysprep refuses to run a command in a guest whose architecture
        does not match the host's, while uploading a file does not care about
        the guest's architecture, whether its cloud-init is sealed, or
        whether it ships ``ssh-keygen`` at all. Deleting the inherited keys
        without replacing them is not portable either -- EL recreates missing
        keys at boot through ``sshd-keygen@``, but a Debian/Ubuntu guest
        without cloud-init would come up with no host keys and a failing sshd.

        They are delivered as a tar archive rather than with ``--upload``
        plus ``--chown``. libguestfs preserves the *source* file's ownership
        on upload, so the keys would otherwise land owned by whatever uid
        boxman runs as on the hypervisor, and ``--chown`` cannot be relied on
        to correct that: guestfs-tools 1.52.0 documents ``--chown
        UID:GID:PATH`` but its parser rejects every form of the argument
        ("invalid format for '--chown' parameter"), while 1.52.2 accepts it.
        A tar entry carries its own uid, gid and mode regardless of the file
        on disk, which works on both -- and keeps the private keys off the
        command line.

        The staging directory is an ordinary host temp directory: under the
        docker-compose runtime ``tempfile.gettempdir()`` is bind-mounted into
        the container at the same absolute path, the same mechanism the XML
        written for ``virsh define`` already relies on.

        Returns:
            The customization arguments that install the keys, and the
            staging directory the caller is responsible for removing.
        """
        # Only the host's disk and the command runner fail operationally
        # here; those are typed as a sanitizer error so they reach the clone
        # policy. Anything else raised while staging is a boxman bug and
        # propagates as itself -- never as an ``auto`` notice.
        try:
            staging_dir = tempfile.mkdtemp(
                prefix=f'boxman-hostkeys-{self.new_vm_name}-')
        except OSError as exc:
            raise CloneSanitizerError(
                f"could not create a staging directory for vm "
                f"{self.new_vm_name}'s ssh host keys: {exc}") from exc

        try:
            for key_type in SSH_HOST_KEY_TYPES:
                private = os.path.join(
                    staging_dir, f'ssh_host_{key_type}_key')
                # -C '' keeps the hypervisor's user@host out of the guest's
                # public keys. -N '' is not a shortcut: an sshd host key
                # cannot be passphrase-protected.
                try:
                    result = _shell_run(
                        f"ssh-keygen -q -t {key_type} -N '' -C '' "
                        f"-f {shlex.quote(private)}",
                        hide=True, warn=True)
                except Exception as exc:
                    raise CloneSanitizerError(
                        f"could not run ssh-keygen for vm "
                        f"{self.new_vm_name}: {exc}") from exc
                if not result.ok or not os.path.isfile(private):
                    detail = (
                        result.stderr or result.stdout or 'unknown error'
                    ).strip()
                    if result.return_code == 127:
                        # a host prerequisite, not something wrong with the
                        # guest: say so, so the summary does not blame it
                        raise CloneSanitizerUnavailableError(
                            "ssh-keygen is not installed on the hypervisor, "
                            "where boxman generates a clone's host keys; "
                            "install the OpenSSH client, or set "
                            "clone_ssh_host_keys: off. Cause: " + detail)
                    raise CloneSanitizerError(
                        f"could not generate a fresh {key_type} ssh host key "
                        f"for vm {self.new_vm_name}: {detail}")

            archive = os.path.join(staging_dir, SSH_HOST_KEY_ARCHIVE)
            try:
                with tarfile.open(archive, 'w') as tar:
                    for name, mode in self.ssh_host_key_files():
                        source = os.path.join(staging_dir, name)
                        entry = tar.gettarinfo(source, arcname=name)
                        # the whole point of the archive: sshd must find its
                        # host keys owned by root, whoever generated them
                        entry.uid = entry.gid = 0
                        entry.uname = entry.gname = 'root'
                        entry.mode = mode
                        with open(source, 'rb') as handle:
                            tar.addfile(entry, handle)
            except (OSError, tarfile.TarError) as exc:
                raise CloneSanitizerError(
                    f"could not write vm {self.new_vm_name}'s ssh host key "
                    f"archive: {exc}") from exc
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        return ['--tar-in', f'{archive}:/etc/ssh'], staging_dir

    @staticmethod
    def ssh_host_key_files() -> list[tuple[str, int]]:
        """Each host key file the clone gets, with the mode sshd expects."""
        files = []
        for key_type in SSH_HOST_KEY_TYPES:
            files.append((f'ssh_host_{key_type}_key', 0o600))
            files.append((f'ssh_host_{key_type}_key.pub', 0o644))
        return files

    @staticmethod
    def assert_customize_invariant(operations: list[str],
                                   customizations: list[str]) -> None:
        """Guard the one virt-sysprep failure mode that is entirely silent.

        ``--operations`` *replaces* virt-sysprep's default operation set, and
        every customization flag (``--upload``, ``--chmod``, ``--hostname``,
        ``--write``, ...) is applied by the ``customize`` operation. Passing a
        customization while ``customize`` is absent from the operation list
        makes virt-sysprep exit 0 having done nothing at all: no warning, no
        diagnostic, and a clone that looks sanitized but is not. Anything that
        adds a customization must add the operation along with it.
        """
        if customizations and 'customize' not in operations:
            raise ProvisionError(
                "internal error: the offline identity pass requested the "
                f"customizations {customizations!r} without the 'customize' "
                "operation; virt-sysprep would silently ignore them")

    def build_sysprep_invocation(
            self, plan: IdentityPlan) -> tuple[list[str], dict[str, Any]]:
        """Build the single ``virt-sysprep`` call that executes *plan*.

        ``--no-selinux-relabel`` is deliberately never passed: relabelling is
        automatic in current guestfs-tools, and suppressing it would leave an
        uploaded host key mislabelled on an SELinux guest, where sshd would
        then refuse to read it.
        """
        operations = list(plan.operations)
        if (plan.needs_customize or plan.customizations) \
                and 'customize' not in operations:
            operations.append('customize')

        self.assert_customize_invariant(operations, plan.customizations)

        return list(plan.customizations), {
            'domain': self.new_vm_name,
            'operations': ','.join(operations),
            'keys_from_stdin': True,
            'warn': True,
            'execution_timeout': self.sysprep_timeout,
            'timeout': self.sysprep_timeout + self.SYSPREP_RUNNER_GRACE,
        }

    def apply_identity_policies(self) -> None:
        """Run the offline identity pass under the configured policies."""
        plan = self.build_identity_plan()

        if not plan.properties:
            self.logger.info(
                f"skipping the offline identity pass for vm "
                f"{self.new_vm_name} (every clone identity policy is off)")
            return

        try:
            self.run_identity_pass(plan)
        except CloneSanitizerError as sanitizer_error:
            if plan.strictest_policy == 'auto':
                degradation = self.degradation_record(plan, sanitizer_error)
                collected = self.info.get(CLONE_DEGRADATIONS_KEY)
                if isinstance(collected, list):
                    collected.append(degradation)
                else:
                    # Direct provider callers do not have a retry wrapper to
                    # re-emit the notice, so retain the normal warning path.
                    self.logger.warning(degradation.message)
                return

            # ``required`` is fail-closed. A cleanup failure is itself
            # terminal and preserves the sanitizer cause in its message and
            # exception chain, avoiding misleading clone retries.
            self.discard_unsafe_clone(sanitizer_error)
            raise

    def degradation_record(
            self, plan: IdentityPlan,
            sanitizer_error: CloneSanitizerError) -> CloneDegradation:
        """Describe an ``auto`` degradation as a record the run can summarise.

        Structured rather than pre-formatted because the closing summary wants
        one compact line per VM, while the warning emitted next to the clone
        carries the full cause.
        """
        return CloneDegradation(
            vm=self.new_vm_name,
            properties=tuple(prop.name for prop in plan.properties),
            policies=tuple(
                f"{prop.config_key}={prop.policy}"
                for prop in plan.properties),
            reason=self.degradation_reason(sanitizer_error),
            cause=str(sanitizer_error),
            message=self.degradation_message(plan, sanitizer_error),
        )

    @staticmethod
    def degradation_reason(
            sanitizer_error: CloneSanitizerError) -> str:
        """Short classification of a failed pass, for the closing summary.

        The full cause goes in the warning beside the clone; a summary line
        needs something that stays readable next to a domain name. It blames
        the guest only when libguestfs said the guest was the problem: a
        missing tool or a sudo rule on the hypervisor is not, and a reader
        sent to inspect the guest for it would look in the wrong place.
        """
        text = str(sanitizer_error).lower()
        if isinstance(sanitizer_error, CloneSanitizerUnavailableError):
            if _CANNOT_OPEN_THE_DISK in text:
                # the tool is there and may be run: "missing or not
                # permitted" would send the reader to look for it
                return UNREADABLE_DISK_REASON
            return 'a required host tool is missing or not permitted'
        if 'timed out' in text:
            return 'the offline identity pass timed out'
        if 'no operating systems were found' in text:
            return 'the guest could not be inspected'
        return 'the offline identity pass failed'

    def degradation_message(self, plan: IdentityPlan,
                            sanitizer_error: CloneSanitizerError) -> str:
        """Describe an ``auto`` degradation, naming every affected property.

        The pass is not atomic -- virt-sysprep can apply one customization
        and then fail on the next -- so this says the guest *may* have kept
        its template identity rather than claiming that it did.
        """
        policies = ', '.join(
            f"{prop.config_key}={prop.policy}" for prop in plan.properties)
        return (
            f"could not complete the offline identity pass for vm "
            f"{self.new_vm_name}; continuing because {policies}. The guest "
            f"may have kept its template's {plan.describe()}. Set the policy "
            f"to required to fail closed. Cause: {sanitizer_error}")

    def run_identity_pass(self, plan: IdentityPlan) -> None:
        """Execute one offline ``virt-sysprep`` pass for *plan*.

        Upstream's ``machine-id`` operation truncates regular
        ``/etc/machine-id`` and ``/var/lib/dbus/machine-id`` files; the
        ``customize`` operation, once enabled, writes a fresh random value
        into ``/etc/machine-id`` instead, which is the stronger guarantee --
        no dependence on the guest regenerating one at boot. ``ssh-hostkeys``
        removes the inherited host keys and the staged uploads replace them.

        This offline pass needs neither cloud-init nor a guest agent, but
        libguestfs must be able to inspect and write the guest. Opaque,
        encrypted and unsupported appliances are handled by the configured
        clone policy.
        """
        try:
            # Staging types its own operational failures -- the host's disk,
            # the command runner -- as CloneSanitizerError, so they reach the
            # clone policy: ``required`` discards the unsanitized clone
            # instead of the retry wrapper retrying it. Anything else it
            # raises is a boxman bug, and is not caught here.
            self.stage_identity_plan(plan)

            # Built outside the sanitizer try/except below on purpose: an
            # invariant violation is a boxman bug, not a guest that cannot be
            # inspected, and must not be degraded into an ``auto`` notice.
            args, kwargs = self.build_sysprep_invocation(plan)

            try:
                result = self.virt_sysprep.execute(*args, **kwargs)
            except invoke.exceptions.CommandTimedOut as exc:
                raise CloneSanitizerError(
                    f"virt-sysprep timed out after {self.sysprep_timeout}s "
                    f"while resetting vm {self.new_vm_name}") from exc
            except Exception as exc:
                raise CloneSanitizerError(
                    f"virt-sysprep could not inspect vm "
                    f"{self.new_vm_name}: {exc}") from exc

            if result.ok:
                self.logger.info(
                    f"reset inherited {plan.describe()} for vm "
                    f"{self.new_vm_name}")
                return

            self.raise_for_sysprep_failure(result)
        finally:
            for staging_dir in plan.staging_dirs:
                shutil.rmtree(staging_dir, ignore_errors=True)

    def raise_for_sysprep_failure(self, result: Any) -> None:
        """Turn a failed ``virt-sysprep`` result into a typed error."""
        if result.return_code in (124, 137):
            raise CloneSanitizerError(
                f"virt-sysprep timed out after {self.sysprep_timeout}s while "
                f"resetting vm {self.new_vm_name}")

        detail = (result.stderr or result.stdout or "unknown error").strip()
        detail_lower = detail.lower()
        binary = os.path.basename(str(self.virt_sysprep.command_path)).lower()
        missing_signature = (
            "command not found" in detail_lower
            or f"{binary}: not found" in detail_lower
            or "no such file or directory" in detail_lower
        )
        configured_binary = str(self.virt_sysprep.command_path).lower()
        sudo_missing = (
            f"sudo: {configured_binary}: command not found" in detail_lower
            or f"sudo: {binary}: command not found" in detail_lower
        )
        missing = (
            result.return_code == 127
            and binary in detail_lower
            and missing_signature
        ) or sudo_missing
        if missing:
            message = (
                "virt-sysprep is not installed in the "
                "active runtime. Install guestfs-tools (Arch/Debian/Ubuntu/"
                "RHEL), app-emulation/guestfs-tools (Gentoo), "
                "nixpkgs#guestfs-tools (NixOS), or libguestfs (Guix), then "
                "retry."
            )
            raise CloneSanitizerUnavailableError(message)
        sudo_denied = (
            "sudo:" in detail_lower
            and (
                "password" in detail_lower
                or "terminal is required" in detail_lower
                or "askpass" in detail_lower
            )
        ) or (
            # a sudoers rule that does not cover virt-sysprep at all
            "is not allowed to execute" in detail_lower
            or "is not in the sudoers" in detail_lower
        )
        if sudo_denied:
            # It used to offer ``use_sudo: false`` to a user "who already
            # has libvirt access". That access is to libvirt, not to the
            # clones' disks, which libvirtd creates for root alone: it is
            # the setup the check below is for.
            message = (
                "virt-sysprep cannot run "
                "non-interactively with the configured sudo policy. Grant "
                "passwordless sudo for virt-sysprep, then retry. Running it "
                "without sudo (provider.libvirt.use_sudo: false, and "
                "virt-sysprep not in force_sudo_commands) is an answer only "
                "where the active user can read and write the clones' "
                "disks: libvirtd creates them for root alone, and access to "
                "libvirt is not access to those files."
            )
            raise CloneSanitizerUnavailableError(message)

        # The pass ran as the user and libguestfs may not open the clone's
        # disk. With qemu:///system and ``use_sudo: false`` that is every
        # clone: libvirtd made the disk, for root alone. Under ``auto`` the
        # clone then kept its template's identity, and the cause read as one
        # more failed pass. Not when sudo was used, or boxman is root: a
        # refusal there has another cause, which this would misname.
        not_permitted = _DISK_NOT_PERMITTED.search(detail)
        if (not_permitted
                and not self.virt_sysprep.tool_needs_sudo()
                and not self.virt_sysprep._runs_as_root()):
            user = _current_user()
            raise CloneSanitizerUnavailableError(
                f"virt-sysprep, run as {user} without sudo, "
                f"{_CANNOT_OPEN_THE_DISK} {self.new_vm_name}: "
                f"{not_permitted.group('disk')}: Permission denied. "
                "libvirtd creates a clone's disk for root alone, and access "
                "to libvirt (the libvirt group) is not access to that file. "
                "Set provider.libvirt.use_sudo to true, or add virt-sysprep "
                "to provider.libvirt.force_sudo_commands, with passwordless "
                f"sudo for virt-sysprep for {user}; then retry.")

        raise CloneSanitizerError(
            "virt-sysprep identity pass failed for vm "
            f"{self.new_vm_name}: {detail}")

    def discard_unsafe_clone(
            self, sanitizer_error: CloneSanitizerError | None = None) -> None:
        """Remove the newly-created clone after identity sanitization fails.

        The domain is undefined without storage flags and, only once it is
        confirmed gone, its own boot disk — the file ``virt-clone`` wrote at
        :attr:`new_image_path` — is removed. Nothing else it references is
        touched: a clone shares its template's CD-ROM media, and
        ``--remove-all-storage`` deleted a template's cloud-init
        ``seed.iso`` along with it (#208).

        If the clone cannot be removed, raise a terminal error containing
        both failure causes.
        """
        identity = file_identities([self.new_image_path]).get(
            self.new_image_path)
        try:
            result = self.virsh.execute(
                "undefine",
                self.new_vm_name,
                warn=True,
            )
        except Exception as cleanup_error:
            sanitizer_detail = (
                str(sanitizer_error) if sanitizer_error is not None
                else 'machine identity reset failed')
            message = (
                f"{sanitizer_detail}; additionally failed to discard unsafe "
                f"clone {self.new_vm_name}: {cleanup_error}. The clone "
                "remains shut off and requires manual cleanup.")
            raise CloneCleanupError(
                message,
                sanitizer_error=sanitizer_error,
                cleanup_error=cleanup_error,
            ) from cleanup_error

        if not result.ok:
            cleanup_detail = (
                result.stderr or result.stdout or 'unknown error').strip()
            sanitizer_detail = (
                str(sanitizer_error) if sanitizer_error is not None
                else 'machine identity reset failed')
            message = (
                f"{sanitizer_detail}; additionally failed to discard unsafe "
                f"clone {self.new_vm_name}: {cleanup_detail}. The clone "
                "remains shut off and requires manual cleanup.")
            error = CloneCleanupError(
                message,
                sanitizer_error=sanitizer_error,
                cleanup_error=cleanup_detail,
            )
            if sanitizer_error is not None:
                raise error from sanitizer_error
            raise error

        path = self.new_image_path
        if not self._confirm_clone_absent():
            self._raise_disk_left(
                sanitizer_error,
                f"could not confirm the clone was undefined, so its disk "
                f"{path} was left in place")
        try:
            # only a disk confirmed gone is nothing left to do; one that
            # cannot be looked up is a disk left behind
            if not entry_exists(path):
                return
            outcome, where = remove_if_unchanged(path, identity)
        except OSError as exc:
            self._raise_disk_left(
                sanitizer_error, f"could not remove its disk {path}: {exc}")
        if outcome in ("restored", "stranded"):
            self._raise_disk_left(
                sanitizer_error,
                f"{path} was replaced after the clone was created and was "
                f"left in place" + (f" (it is at {where})" if where else ""))
        if outcome == "removed":
            refresh_pools_holding(self.virsh, [path])

    def _confirm_clone_absent(self) -> bool:
        """True only when a successful listing no longer shows the clone —
        a failed query is never read as "gone" (see
        ``DestroyVM.confirm_absent``)."""
        try:
            listing = self.virsh.execute("list", "--all", "--name", warn=True)
        except Exception:
            return False
        names = listed_domain_names(listing)
        return names is not None and self.new_vm_name not in names

    def _raise_disk_left(self,
                         sanitizer_error: CloneSanitizerError | None,
                         cleanup_detail: str) -> NoReturn:
        """Raise the terminal error for a clone whose disk stayed behind."""
        sanitizer_detail = (
            str(sanitizer_error) if sanitizer_error is not None
            else 'machine identity reset failed')
        error = CloneCleanupError(
            f"{sanitizer_detail}; additionally failed to discard unsafe "
            f"clone {self.new_vm_name}: {cleanup_detail}. It requires "
            f"manual cleanup.",
            sanitizer_error=sanitizer_error,
            cleanup_error=cleanup_detail,
        )
        if sanitizer_error is not None:
            raise error from sanitizer_error
        raise error

    def clone(self) -> bool:
        """
        Clone the vm and start it.

        Returns:
            True if all operations were successful, False otherwise
        """
        if not self.create_clone():
            return False

        return True

    def remove_network_interfaces(self) -> bool:
        """
        Remove all network interfaces from the cloned vm.

        This ensures we start with a clean slate and can add the interfaces
        specified in the configuration.

        Returns:
            True if successful, False otherwise
        """
        try:
            vm_name = self.new_vm_name
            # use virsh domiflist to get the network interfaces
            result = self.virsh.execute("domiflist", vm_name, warn=True)
            if not result.ok:
                self.logger.error(f"Failed to get interface list for VM {vm_name}")
                return False

            # parse the output to extract interface information
            interfaces = [
                (row.type, row.source, row.mac)
                for row in parse_domiflist(result.stdout)
            ]

            self.logger.info(
                f"found {len(interfaces)} network interfaces to remove from the vm {vm_name}")

            # Remove each interface
            for iface_type, _source, mac in interfaces:
                self.logger.info(f"removing interface with MAC {mac} from the vm {vm_name}")

                # Use the detach-interface command with the correct type and MAC
                remove_result = self.virsh.execute(
                    "detach-interface",
                    self.new_vm_name,
                    iface_type,  # Use the actual interface type from domiflist
                    f"--mac={mac}",
                    "--config",  # Make change persistent
                    warn=True
                )

                if not remove_result.ok:
                    self.logger.warning(
                        f"failed to remove interface with mac {mac}: {remove_result.stderr}")
                else:
                    self.logger.info(f"successfully removed interface with mac {mac}")

            return True
        except Exception as exc:
            self.logger.error(f"Error removing network interfaces: {exc}")
            return False
