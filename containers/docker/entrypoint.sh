#!/bin/bash
set -e

# Report a problem this script cannot repair, then idle instead of exiting.
#
# `restart: unless-stopped` restarts the container whatever the exit status,
# so exiting turns one failure into an endless loop: the same error scrolls
# past every few seconds, `docker exec` is refused because the container is
# always "restarting", and whatever depends on the container fails in ways
# that point elsewhere (#205). Idling leaves the explanation at the end of
# `docker logs` and the container open for inspection. Nothing else is
# started, so libvirtd never runs against state known to be broken.
#
# The diagnosis also goes to $STARTUP_FAILURE, where boxman's readiness
# check finds it: without it boxman could only time out waiting for a
# libvirtd that is never coming, and then recreate a container that stops
# at the same problem.
STARTUP_FAILURE=/run/boxman/startup-failure
rm -f "$STARTUP_FAILURE"

fail_without_restarting() {
    mkdir -p "${STARTUP_FAILURE%/*}"
    printf '%s\n' "$1" > "$STARTUP_FAILURE"
    {
        echo "ERROR: $1"
        echo "The container is idling instead of exiting, so that it does" \
             "not restart in a loop. Fix the problem above, then restart it."
    } >&2
    trap 'exit 1' TERM INT
    while :; do
        sleep 3600 &
        wait $!
    done
}

# Ensure required directories exist
mkdir -p /var/run/libvirt /var/lib/libvirt/images /etc/boxman/ssh

# ---------------------------------------------------------------------------
# Seed the persisted libvirt state directories (#164 FB-2, #205).
#
# /etc/libvirt and /var/lib/libvirt/qemu are bind-mounted from the host so
# domains, networks, snapshot metadata and NVRAM outlive the container, and
# the mount hides the configuration baked into the image. Every start
# restores whatever the image's pristine stash holds that the host directory
# lacks: the lot on a first run, the odd file on a damaged one.
#
# This used to happen only when a directory was empty. One holding just the
# nwfilter/ and secrets/ that libvirtd creates for itself then counted as
# seeded, and the missing default network wedged the container in a restart
# loop. Paths already present are never overwritten, so an upgrade still
# cannot clobber a live installation with image defaults.
# ---------------------------------------------------------------------------
seed_state_dir() {
    container_path="$1"
    subdir="$2"
    # What was restored goes to the log as it happens; what could not be
    # is kept as well, for the diagnosis.
    if { problems=$(/opt/boxman/seed-libvirt-state.sh \
            "$container_path" "/opt/boxman/pristine/$subdir" 2>&1 1>&3); } 3>&1
    then
        return 0
    fi
    fail_without_restarting \
"$container_path is incomplete or damaged and could not be repaired from
the image.
$problems
It is the host directory ${BOXMAN_DATA_DIR:-./data}/$subdir. To reset it,
stop the container and move that directory aside: it is seeded afresh on
the next start, but the libvirt state kept in it (domain and network
definitions, snapshot metadata, NVRAM) does not come back with it."
}

seed_state_dir /etc/libvirt etc-libvirt
seed_state_dir /var/lib/libvirt/qemu var-lib-libvirt-qemu

# Hand the state trees to the host user where libvirt permits it.
#
# `cp -a` above copies the image's root:root 0700 onto the bind-mount
# target, so without this the host-side /etc/libvirt is unreadable to the
# user who owns the project and they cannot so much as look at their own
# domain XML. libvirtd runs as root here and reads and writes these
# regardless of who owns them, and a migrated instance already arrives
# user-owned because that copy is extracted host-side.
#
# /var/lib/libvirt/qemu is included but does not stay: libvirt's QEMU
# driver resets its own state directories to the user/group from
# qemu.conf, which this image sets to root. That is libvirt's call, not
# ours, and nothing depends on winning it — destroy-runtime removes
# root-owned leftovers through its containerised fallback.
#
# Run on every start rather than only after seeding, so directories
# libvirtd created during the previous session are picked up too.
if [ -n "${HOST_UID:-}" ] && [ "$HOST_UID" != "0" ]; then
    chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" \
        /etc/libvirt /var/lib/libvirt/qemu 2>/dev/null || true
fi

# Ensure the bind-mount root (common ancestor of project dir and workdirs)
# exists inside the container.
if [ -n "$BOXMAN_BIND_MOUNT_ROOT" ] && [ "$BOXMAN_BIND_MOUNT_ROOT" != "." ]; then
    mkdir -p "$BOXMAN_BIND_MOUNT_ROOT"
    echo "Ensured bind-mount root exists: $BOXMAN_BIND_MOUNT_ROOT"
fi

# Add host user to container's /etc/passwd so libvirtd can resolve the peer UID
if [ -n "$HOST_UID" ] && [ "$HOST_UID" != "0" ]; then
    if ! getent group "$HOST_GID" &>/dev/null; then
        groupadd -g "$HOST_GID" hostuser 2>/dev/null || true
    fi
    if ! getent passwd "$HOST_UID" &>/dev/null; then
        useradd -u "$HOST_UID" -g "$HOST_GID" -M -s /sbin/nologin -d /nonexistent hostuser 2>/dev/null || true
    fi
    echo "Registered host user: uid=$HOST_UID gid=$HOST_GID"
fi

# Ensure qemu_user home dir and ssh dir exist
mkdir -p /home/qemu_user/.ssh
chmod 700 /home/qemu_user /home/qemu_user/.ssh
chown -R qemu_user:qemu_user /home/qemu_user

# If SSH key doesn't exist yet in the bind-mounted dir, generate it
if [ ! -f /etc/boxman/ssh/id_ed25519 ]; then
    ssh-keygen -t ed25519 -f /etc/boxman/ssh/id_ed25519 -N "" -C "boxman-libvirt-container"
    echo "Generated new SSH key pair in /etc/boxman/ssh/"
fi

# Install the public key for qemu_user
cp /etc/boxman/ssh/id_ed25519.pub /home/qemu_user/.ssh/authorized_keys
chmod 600 /home/qemu_user/.ssh/authorized_keys
chown qemu_user:qemu_user /home/qemu_user/.ssh/authorized_keys

# ---------------------------------------------------------------------------
# Inject global SSH public keys into qemu_user's authorized_keys.
#
# NOTE: This entrypoint does NOT read boxman.yml directly. Keys from the
# boxman.yml ssh.authorized_keys section are resolved on the Python side
# by BoxmanManager.get_global_authorized_keys() and must be written to
# ${BOXMAN_DATA_DIR}/ssh/global_authorized_keys before the container starts.
# See BoxmanManager.write_global_authorized_keys_file().
#
# Two injection mechanisms:
#   1. BOXMAN_SSH_PUBKEY env var  — passed via docker-compose.yml, supports
#      one or more newline-separated literal key strings.
#   2. /etc/boxman/ssh/global_authorized_keys — bind-mounted file written
#      by the Python side after resolving boxman.yml entries.
# ---------------------------------------------------------------------------

# 1. BOXMAN_SSH_PUBKEY env var
if [ -n "$BOXMAN_SSH_PUBKEY" ]; then
    echo "$BOXMAN_SSH_PUBKEY" >> /home/qemu_user/.ssh/authorized_keys
    n_keys=$(echo "$BOXMAN_SSH_PUBKEY" | grep -c '^ssh-' || true)
    echo "Added ${n_keys} key(s) from BOXMAN_SSH_PUBKEY to qemu_user authorized_keys"
fi

# 2. global_authorized_keys file (written by BoxmanManager.write_global_authorized_keys_file)
if [ -f /etc/boxman/ssh/global_authorized_keys ]; then
    cat /etc/boxman/ssh/global_authorized_keys >> /home/qemu_user/.ssh/authorized_keys
    echo "Added keys from /etc/boxman/ssh/global_authorized_keys to qemu_user authorized_keys"
fi

# Deduplicate authorized_keys (preserve order, skip blank lines)
if command -v awk &>/dev/null; then
    awk 'NF && !seen[$0]++' /home/qemu_user/.ssh/authorized_keys > /home/qemu_user/.ssh/authorized_keys.tmp
    mv /home/qemu_user/.ssh/authorized_keys.tmp /home/qemu_user/.ssh/authorized_keys
fi

chmod 600 /home/qemu_user/.ssh/authorized_keys
chown qemu_user:qemu_user /home/qemu_user/.ssh/authorized_keys

# Make SSH keys readable by the host user
chmod 644 /etc/boxman/ssh/id_ed25519.pub
chmod 600 /etc/boxman/ssh/id_ed25519
if [ -n "$HOST_UID" ]; then
    chown "$HOST_UID" /etc/boxman/ssh/id_ed25519 /etc/boxman/ssh/id_ed25519.pub
fi

# ---------------------------------------------------------------------------
# Write the host-side convenience ssh config for this container to $1:
# Host boxman-$2 on 127.0.0.1 port $3, with the identity file $4.
#
# $4 is a host path under BOXMAN_DATA_DIR, and the project directory it lives
# under may hold a blank, which split it into arguments OpenSSH refuses. It
# is written double-quoted, with each % doubled, since OpenSSH expands
# %-tokens in IdentityFile (#223) -- the rule boxman's own ssh_config follows.
# A path that no spelling carries is refused: a double quote, a line break,
# '${' (expanded as an environment variable, with no escape), or a backslash
# before a quote or a backslash, or at its end (an escape from OpenSSH 8.7
# on, literal before it). Refused means an error on stderr, a nonzero
# status, and nothing written -- never a file OpenSSH refuses.
# ---------------------------------------------------------------------------
write_boxman_ssh_conf() {
    local conf="$1" instance="$2" port="$3" identity="$4"
    case $identity in
        *'"'* | *$'\n'* | *$'\r'* | *'${'* | *'\\'* | *"\\'"* | *'\')
            printf 'ERROR: %s not written: OpenSSH cannot read the identity file path %q back as written\n' \
                "$conf" "$identity" >&2
            return 1 ;;
    esac
    {
        printf 'Host boxman-%s\n' "$instance"
        printf '    HostName 127.0.0.1\n'
        printf '    Port %s\n' "$port"
        printf '    User qemu_user\n'
        printf '    IdentityFile "%s"\n' "${identity//%/%%}"
        printf '    StrictHostKeyChecking no\n'
        printf '    UserKnownHostsFile /dev/null\n'
        printf '    LogLevel ERROR\n'
    } > "$conf"
}

# Generate ssh_config for host-side convenience
HOST_DATA_DIR="${BOXMAN_DATA_DIR:-./data}"
INSTANCE_NAME="${BOXMAN_INSTANCE_NAME:-default}"

# Resolve the absolute path to the SSH key for the IdentityFile directive.
# When BOXMAN_DATA_DIR is an absolute path (e.g. set by the runtime to the
# deployed .boxman/runtime/docker/data), use it directly.  Otherwise fall
# back to /etc/boxman/ssh which is the container-internal bind-mount target.
if [[ "${BOXMAN_DATA_DIR}" == /* ]]; then
    SSH_IDENTITY_FILE="${BOXMAN_DATA_DIR}/ssh/id_ed25519"
else
    SSH_IDENTITY_FILE="/etc/boxman/ssh/id_ed25519"
fi

# A refused path is reported, not fatal: the file is a convenience, and
# exiting under `set -e` would restart the container in a loop (#205).
if write_boxman_ssh_conf /etc/boxman/ssh/boxman.conf "$INSTANCE_NAME" \
        "${BOXMAN_SSH_PORT:-2222}" "$SSH_IDENTITY_FILE"; then
    if [ -n "$HOST_UID" ]; then
        chown "$HOST_UID" /etc/boxman/ssh/boxman.conf
    fi
    echo "SSH config written to ${HOST_DATA_DIR}/ssh/boxman.conf"
else
    echo "ERROR: ${HOST_DATA_DIR}/ssh/boxman.conf was not written (see" \
         "above); the container stays up without it." >&2
fi

# Regenerate SSH host keys if missing
ssh-keygen -A 2>/dev/null || true

# Clean up stale sockets
rm -f /var/run/libvirt/libvirt-sock /var/run/libvirt/libvirt-sock-ro

# Start supervisord in background
/usr/bin/supervisord -c /etc/supervisord.conf &
SUPERVISOR_PID=$!

# Wait for libvirtd socket to become available
echo "Waiting for libvirtd..."
for i in $(seq 1 30); do
    if [ -S /var/run/libvirt/libvirt-sock ]; then
        echo "libvirtd socket is up."
        break
    fi
    sleep 1
done

if [ ! -S /var/run/libvirt/libvirt-sock ]; then
    echo "ERROR: libvirtd socket did not appear within 30s"
    cat /var/log/supervisor/libvirtd.stderr.log 2>/dev/null || true
fi

# Start the default network if not already active.
#
# A failure here is reported, not fatal. Exiting under `set -e` turned any
# problem with the network definition into a restart loop (#205), and
# libvirtd and sshd are worth keeping up while it is fixed.
#
# `net-info` is read in English, as boxman reads virsh: libvirt translates
# its labels and values (`Aktiv: nein` in a container set to German), and
# LANGUAGE would translate them even under C.UTF-8.
start_default_network() {
    if LC_ALL=C.UTF-8 LANGUAGE= virsh net-info default 2>/dev/null | grep -q "Active.*no"; then
        echo "Starting default network..."
        virsh net-start default || return 1
    elif ! virsh net-info default &>/dev/null; then
        echo "Defining and starting default network..."
        { virsh net-define /etc/libvirt/qemu/networks/default.xml &&
            virsh net-start default; } || return 1
    fi
}

default_network_ok=1
start_default_network || default_network_ok=

if [ -n "$default_network_ok" ]; then
    echo "libvirt is ready."
else
    echo "ERROR: libvirt's default network could not be defined or started" \
         "(see the virsh error above); the container stays up without" \
         "it. Its definition is" \
         "${BOXMAN_DATA_DIR:-./data}/etc-libvirt/qemu/networks/default.xml" \
         "on the host: if that file is damaged, remove it and restart the" \
         "container to restore the image's copy." >&2
fi

wait $SUPERVISOR_PID
