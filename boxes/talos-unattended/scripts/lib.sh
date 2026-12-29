# shellcheck shell=bash
# shellcheck disable=SC2034  # the variables set here are read by the sourcing scripts
# Shared by the host-side scripts of boxes/talos-unattended (install.sh,
# preflight.sh, control-exec.sh, status.sh). Sourced, never run. The caller
# sets PROG before sourcing.
#
# Inputs are read the way gen-config.sh reads them: versions.env pins are
# defaults for any variable the environment does not set, then the inputs
# file (--inputs, default inputs.env beside conf.yml when it exists) is
# sourced over them. In a boxman hook, only the exported environment is used.

BOX_DIR=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
SCRIPTS=$BOX_DIR/scripts
PYTHON=${TALOS_PYTHON:-python3}

log() { printf '%s: %s\n' "${PROG:-talos}" "$*" >&2; }
die() { printf '%s: error: %s\n' "${PROG:-talos}" "$*" >&2; exit "${DIE_STATUS:-1}"; }
# drift: the cluster is not what this driver set up; a person decides what next
drift() { DIE_STATUS=3 die "$@"; }

# not_a_hook: forget the boxman hook whose environment this run inherited (a
# shell or a task started from one); a person started it, for this box
not_a_hook() {
    unset BOXMAN_HOOK BOXMAN_PROJECT BOXMAN_RUNTIME BOXMAN_UP_RUN_ID BOXMAN_UP_FORCE \
          BOXMAN_UP_RECORD BOXMAN_UP_PENDING_RECORD
}

# load_inputs [FILE]: the version set, then the private inputs file. The
# driver names no FILE in a hook, so a run given one is not a hook
load_inputs() {
    local file=${1:-} versions=$BOX_DIR/versions.env line key value
    [ -r "$versions" ] || die "cannot read the version set $versions"
    [ -z "$file" ] || not_a_hook
    PINNED=()
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*) continue ;; esac
        [[ $line =~ ^([A-Z][A-Z0-9_]*)=([A-Za-z0-9._:/@+-]*)$ ]] \
            || die "$versions: expected KEY=value, got: $line"
        key=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
        PINNED+=("$key=$value")
        [ -n "${!key+set}" ] || export "$key=$value"
    done < "$versions"
    # Hooks share the environment that rendered conf.yml. Re-sourcing a
    # file here could check one project and provision another.
    if [ -n "${BOXMAN_HOOK:-}" ]; then
        INPUTS_FILE=""
        return
    fi
    if [ -z "$file" ] && [ -e "$BOX_DIR/inputs.env" ]; then
        file=$BOX_DIR/inputs.env
    fi
    INPUTS_FILE=$file
    if [ -n "$file" ]; then
        [ -r "$file" ] || die "cannot read inputs file $file"
        set -a
        # shellcheck disable=SC1090
        . "$file"
        set +a
    fi
}

# read_facts: the rendered conf.yml, as box-facts.py prints it
read_facts() {
    local out kind a b c d e f g h conf=${TALOS_CONF:-$BOX_DIR/conf.yml}
    [ -z "${BOXMAN_HOOK:-}" ] || conf=${BOXMAN_CONF_FILE:?hook needs BOXMAN_CONF_FILE}
    out=$(cd "$BOX_DIR" && "$PYTHON" "$SCRIPTS/box-facts.py" "$conf") \
        || die "cannot render conf.yml (is boxman importable by $PYTHON, and are the inputs complete?)"
    VM_DOMAIN=(); VM_CLUSTER=(); VM_NAME=(); VM_VCPUS=(); VM_MEM=(); VM_DISK=(); VM_MAC=(); VM_ROLE=()
    while read -r kind a b c d e f g h; do
        case "$kind" in
            project)   PROJECT=$a ;;
            uri)       LIBVIRT_URI=$a ;;
            use_sudo)  USE_SUDO=$a ;;
            workspace) WORKSPACE=$a ;;
            admin)     CONTROL_USER=$a ;;
            network)   NETWORK=$a NET_ADDR=$b NET_MASK=$c ;;
            template)  TEMPLATE=$a TEMPLATE_DIR=$b TEMPLATE_DISK=$c ;;
            vm)
                VM_DOMAIN+=("$a"); VM_CLUSTER+=("$b"); VM_NAME+=("$c"); VM_VCPUS+=("$d")
                VM_MEM+=("$e"); VM_DISK+=("$f"); VM_MAC+=("$g"); VM_ROLE+=("$h") ;;
            *) die "box-facts.py: unexpected line: $kind $a" ;;
        esac
    done <<< "$out"
    CONTROL_DOMAIN=""
    local i
    for i in "${!VM_DOMAIN[@]}"; do
        [ "${VM_ROLE[$i]}" = control ] && CONTROL_DOMAIN=${VM_DOMAIN[$i]}
    done
    DRIVER_DIR=${TALOS_DRIVER_DIR:-$WORKSPACE/driver}
    RECORD=$DRIVER_DIR/run.env
    KNOWN_HOSTS=$DRIVER_DIR/known_hosts
    HOST_KEY_ALIAS=control.$PROJECT
    # the control VM's copy of this box, beside its private state
    REMOTE_BOX=${TALOS_CONTROL_BOX:-talos-unattended}
}

# bind_driver_dir: create the driver's directory at its checked physical
# path (outside every git checkout, private) and use only that path from then
# on: it receives the run record, the pinned host key, a kubeconfig and,
# transiently, the cluster state archive
bind_driver_dir() {
    local phys
    phys=$(physical_path "$DRIVER_DIR") || die "cannot resolve the driver's directory $DRIVER_DIR"
    ! below "$phys" "$BOX_DIR" || die "the driver's directory $phys is inside the box"
    outside_checkouts "$phys" "the driver's directory"
    private_dir "$phys"
    [ "$(cd -P -- "$phys" && pwd -P)" = "$phys" ] \
        || die "the driver's directory $phys changed under us (a component was swapped for a link)"
    DRIVER_DIR=$phys
    RECORD=$DRIVER_DIR/run.env
    KNOWN_HOSTS=$DRIVER_DIR/known_hosts
}

# vsh ARGS: virsh on this box's libvirt connection. Read-only queries and the
# guest agent only; the driver never changes a domain, network or volume.
# The scripts read virsh's words (a domain's state, domblkinfo's labels), so
# virsh is asked for English whatever the host speaks: LC_ALL=C.UTF-8, and an
# empty LANGUAGE, by which glibc would still translate. The two stand before
# sudo, so that a sudoers rule naming virsh still matches. Every virsh call
# of the box goes through here.
vsh() {
    if [ "${USE_SUDO:-false}" = true ]; then
        LC_ALL=C.UTF-8 LANGUAGE='' sudo -n virsh -c "$LIBVIRT_URI" "$@"
    else
        LC_ALL=C.UTF-8 LANGUAGE='' virsh -c "$LIBVIRT_URI" "$@"
    fi
}

# private_dir DIR: create DIR 0700 (and refuse one others can read)
private_dir() {
    local dir=$1
    ( umask 077 && mkdir -p -- "$dir" ) || die "cannot create $dir"
    chmod 0700 "$dir" || die "cannot make $dir private"
}

# outside_checkouts PATH WHAT: refuse a PATH in, or possibly in, a git
# checkout. Fail closed, like gen-config.sh: the nearest existing directory is
# resolved first, every parent is searched for a .git, and git, when there,
# must positively say "not a git repository".
outside_checkouts() {
    local path=$1 what=$2 probe physical dir answer
    probe=$path
    while [ ! -e "$probe" ]; do probe=$(dirname -- "$probe"); done
    [ -d "$probe" ] || die "$what $path: $probe is not a directory"
    physical=$(cd -P -- "$probe" 2>/dev/null && pwd -P) \
        || die "cannot resolve $probe; refusing to keep $what below it"
    dir=$physical
    while :; do
        [ -x "$dir" ] || die "cannot inspect $dir for a git checkout; refusing to keep $what below it"
        # git's own test, as in gen-config.sh: a .git file or link (worktree,
        # submodule), or a .git directory with a HEAD; one we cannot read
        # counts as a checkout
        if [ -L "$dir/.git" ] || { [ -e "$dir/.git" ] && [ ! -d "$dir/.git" ]; }; then
            die "$what $path is inside a git checkout ($dir/.git); keep cluster secrets out of repositories"
        elif [ -d "$dir/.git" ]; then
            [ -r "$dir/.git" ] && [ -x "$dir/.git" ] || die "cannot inspect $dir/.git; refusing to keep $what below it"
            [ ! -e "$dir/.git/HEAD" ] || die "$what $path is inside a git checkout ($dir/.git); keep cluster secrets out of repositories"
        fi
        [ "$dir" = / ] && break
        dir=$(dirname -- "$dir")
    done
    if command -v git >/dev/null 2>&1; then
        if answer=$(LC_ALL=C git -C "$physical" rev-parse --is-inside-work-tree 2>&1); then
            die "$what $path is inside a git repository; keep cluster secrets out of repositories"
        fi
        case "$answer" in
            *"not a git repository"*) ;;
            *) die "cannot tell whether $path is in a git repository (git: ${answer:-no output})" ;;
        esac
    fi
}

# physical_path PATH: PATH with every existing component resolved through
# symlinks (cd -P) and the not-yet-existing tail appended. Refuses relative
# paths and . or .. components: below a directory that does not exist yet
# they would only be resolved by a later mkdir, after this check.
physical_path() {
    local path=$1 probe physical rest
    case "$path" in /*) ;; *) echo "not an absolute path: $path" >&2; return 1 ;; esac
    case "$path/" in */./*|*/../*) echo "$path has . or .. components" >&2; return 1 ;; esac
    path=$(printf '%s' "$path" | tr -s /)
    [ "$path" = / ] || path=${path%/}
    probe=$path
    while [ ! -e "$probe" ] && [ ! -L "$probe" ]; do probe=$(dirname -- "$probe"); done
    [ -d "$probe" ] || { echo "$probe is not a directory" >&2; return 1; }
    physical=$(cd -P -- "$probe" 2>/dev/null && pwd -P) || { echo "cannot resolve $probe" >&2; return 1; }
    rest=${path:${#probe}}
    rest=${rest#/}
    if [ -n "$rest" ]; then printf '%s\n' "${physical%/}/$rest"; else printf '%s\n' "$physical"; fi
}

# below PATH DIR: PATH is DIR or lies below it (both absolute, lexically;
# pass physical_path results to compare where the data actually lands)
below() {
    local path=${1%/} dir=${2%/}
    [ "$path" = "$dir" ] || [ "${path#"$dir"/}" != "$path" ]
}

# record_get KEY: a value from the run record, empty when absent
record_get() {
    [ -r "$RECORD" ] || return 0
    awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$RECORD"
}

# record_set KEY VALUE: replace KEY in the run record, atomically
record_set() {
    local tmp
    tmp=$(mktemp "$RECORD.XXXXXX") || die "cannot write $RECORD"
    { [ -r "$RECORD" ] && awk -F= -v k="$1" '$1 != k' "$RECORD"; printf '%s=%s\n' "$1" "$2"; } > "$tmp"
    if ! chmod 0600 "$tmp" || ! mv -f "$tmp" "$RECORD"; then
        die "cannot write $RECORD"
    fi
}

# domain_state DOMAIN: running, shut off, ...; "absent" only when a complete
# listing does not name it, "unreadable" when libvirt did not answer
domain_state() {
    local state names
    if state=$(vsh domstate "$1" 2>/dev/null); then
        printf '%s\n' "$state" | sed -n '1{s/[[:space:]]*$//;p}'
    elif names=$(vsh list --all --name 2>/dev/null) && ! grep -qxF -- "$1" <<< "$names"; then
        echo absent
    else
        echo unreadable
    fi
}

# domain_uuid DOMAIN: its uuid; empty, and a failure, when it cannot be read
domain_uuid() { vsh domuuid "$1" 2>/dev/null | sed -n '1{s/[[:space:]]*$//;p}'; }

# lease_ips MAC: the IPv4 leases the fabric network holds for MAC
lease_ips() {
    vsh net-dhcp-leases "$NETWORK" --mac "$1" 2>/dev/null \
        | awk -v mac="$1" 'tolower($3) == tolower(mac) && $4 == "ipv4" { sub(/\/.*/, "", $5); print $5 }' \
        | sort -u
}

# ssh_opts: every ssh to the control VM: the operator key only, the pinned
# host key only, nothing from the user's ssh config, never a prompt
ssh_opts() {
    SSH_OPTS=(-F /dev/null
        -o BatchMode=yes -o IdentitiesOnly=yes -o "IdentityFile=$TALOS_OPERATOR_KEY"
        -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$KNOWN_HOSTS"
        -o GlobalKnownHostsFile=/dev/null -o "HostKeyAlias=$HOST_KEY_ALIAS"
        -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4
        -o LogLevel=ERROR)
}
