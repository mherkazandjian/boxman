#!/bin/sh
# What the integration tier needs of the test-runner VM, checked in the VM.
#
#   make test-vm-check
#   ssh ... 'sh -s -- <containerlab version> <oras version> <disk size>' \
#       < check-tools.sh
#
# The two versions are the ones conf.yml pins (CONTAINERLAB_VERSION and
# ORAS_VERSION in its cloud-init), and the size is its template's disk_size,
# as it is written there (100G); the Makefile reads the three from there.
#
# Prints one line a check and exits 1 when one fails. A tool that is missing
# or at another version, or a disk smaller than the config gives it, means
# the VM was cloned from a base template built before conf.yml was what it is
# now: `make test-vm-up` reuses a template that is already there, however old.

want_containerlab=${1:?the containerlab version conf.yml pins}
want_oras=${2:?the oras version conf.yml pins}
want_disk=${3:?the disk_size conf.yml gives the runner, as it is there: 100G}
kvm=${TEST_RUNNER_KVM:-/dev/kvm}

want_gb=${want_disk%G}
case "$want_gb" in
    # no G, no number, or one the shell would read as octal
    "$want_disk" | '' | 0* | *[!0-9]*)
        echo "check-tools.sh: the disk size is given as conf.yml has it," \
            "a number of GB and a G (100G), not: $want_disk" >&2
        exit 2 ;;
esac

# How far short of the disk the root filesystem may be, in hundredths of the
# disk. The filesystem is always smaller: the image has two more partitions
# (EFI and /boot, about 1 GB), and ext4 keeps its own tables and journal
# (under 2%). A 60G disk gave a root of 58 GB, and a 100G one gives about 97:
# 3% short. 10 allows three times that, for an image laid out otherwise,
# and is nowhere near the case this is for: a runner from the 60G template
# is 42% short of 100G. What it lets through is a disk_size raised by less
# than a tenth.
slack=10

missing=0
unmeasured=0
no_kvm=0

# has VERSION TEXT: whether one of TEXT's words is VERSION.
#
# A word is what whitespace separates, and it is compared whole, as a string.
# So 1.3.6 is not found in 11.3.6 or 1.3.60, and not in 1.3.6.1, 1.3.6-rc.1
# or 1.3.6+unreleased either: those are other builds than the release the
# config pins, which is what this check is there to tell apart. Nor in
# v1.3.6: neither tool prints its version so, and a form neither prints is
# not one to accept unseen.
#
# The body is a subshell, so that "set -f" stays in it: TEXT's words are
# words, not patterns for the names of files (a "*" in it would otherwise
# become the files of the directory this runs in).
has() (
    set -f
    for word in $2; do
        if [ "$word" = "$1" ]; then
            exit 0
        fi
    done
    exit 1
)

# pinned NAME VERSION COMMAND...: NAME answers COMMAND with VERSION
pinned() {
    name=$1 want=$2
    shift 2
    if ! command -v "$name" >/dev/null 2>&1; then
        echo "MISSING  $name: not installed (conf.yml installs $want)"
        missing=1
    elif answer=$("$@" 2>&1) && has "$want" "$answer"; then
        echo "ok       $name $want"
    else
        echo "MISSING  $name $want: another version is installed"
        missing=1
    fi
}

# present NAME: NAME is on PATH (it comes from an Ubuntu package, unpinned)
present() {
    if command -v "$1" >/dev/null 2>&1; then
        echo "ok       $1"
    else
        echo "MISSING  $1: not installed"
        missing=1
    fi
}

# root_kb: the size of the root filesystem in 1024-byte blocks: the second
# word of the second line POSIX df prints, or nothing
root_kb() {
    df -Pk / 2>/dev/null | {
        read -r _header
        read -r _device blocks _rest
        printf '%s' "$blocks"
    }
}

# disk SIZE: the root filesystem is the one of a disk of SIZE GB. A VM keeps
# the disk it was cloned with, so one from a template built while the config
# gave a smaller disk is that much smaller, and virt-clone refuses a clone in
# the middle of a tier for the room it lacks.
disk() {
    have_kb=$(root_kb)
    case "$have_kb" in
        '' | *[!0-9]*)
            echo "MISSING  disk ${1}G: df did not give the size of /"
            unmeasured=1
            return ;;
    esac
    # in GB as `df -h` shows it, which rounds up
    have_gb=$(( (have_kb + 1048575) / 1048576 ))
    if [ $(( have_kb * 100 )) -ge $(( $1 * 1048576 * (100 - slack) )) ]; then
        echo "ok       disk ${1}G (/ is ${have_gb}G)"
    else
        echo "MISSING  disk ${1}G: / is ${have_gb}G"
        missing=1
    fi
}

pinned containerlab "$want_containerlab" containerlab version
pinned oras "$want_oras" oras version
present virt-sysprep
present docker
disk "$want_gb"

if [ -e "$kvm" ]; then
    echo "ok       $kvm"
else
    echo "MISSING  $kvm: the integration tier boots VMs in this VM"
    no_kvm=1
fi

if [ "$missing" = 1 ]; then
    cat >&2 <<'WHY'

The runner is not the one data/dev/test-runner/conf.yml describes: it lacks
a tool the config installs, or has another version of it, or its disk is
smaller than the config gives it. It was cloned from a base template
(test-runner-ubuntu-24.04-base-template) built before the config was what it
is now, and `make test-vm-up` reuses a template that is already there.
Rebuild the template and the runner:

    make test-vm-destroy
    make test-vm-up rebuild=1
WHY
fi
if [ "$unmeasured" = 1 ]; then
    cat >&2 <<'WHY'

The size of the runner's root filesystem could not be read: `df -Pk /` gave
no second line with a number of blocks in it.
WHY
fi
if [ "$no_kvm" = 1 ]; then
    cat >&2 <<'WHY'

There is no /dev/kvm in the runner: nested virtualization is off on the
host (cat /sys/module/kvm_intel/parameters/nested, or kvm_amd).
WHY
fi
[ "$missing" = 0 ] && [ "$unmeasured" = 0 ] && [ "$no_kvm" = 0 ]
