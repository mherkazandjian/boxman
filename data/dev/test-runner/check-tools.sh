#!/bin/sh
# What the integration tier needs of the test-runner VM, checked in the VM.
#
#   make test-vm-check
#   ssh ... 'sh -s -- <containerlab version> <oras version>' < check-tools.sh
#
# The two versions are the ones conf.yml pins (CONTAINERLAB_VERSION and
# ORAS_VERSION in its cloud-init); the Makefile reads them from there.
#
# Prints one line a check and exits 1 when one fails. A tool that is missing,
# or at another version, means the VM was cloned from a base template built
# before conf.yml installed it: `make test-vm-up` reuses a template that is
# already there, however old.

want_containerlab=${1:?the containerlab version conf.yml pins}
want_oras=${2:?the oras version conf.yml pins}
kvm=${TEST_RUNNER_KVM:-/dev/kvm}

missing=0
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

pinned containerlab "$want_containerlab" containerlab version
pinned oras "$want_oras" oras version
present virt-sysprep
present docker

if [ -e "$kvm" ]; then
    echo "ok       $kvm"
else
    echo "MISSING  $kvm: the integration tier boots VMs in this VM"
    no_kvm=1
fi

if [ "$missing" = 1 ]; then
    cat >&2 <<'WHY'

The runner lacks what data/dev/test-runner/conf.yml installs. It was cloned
from a base template (test-runner-ubuntu-24.04-base-template) built before
the config installed it, and `make test-vm-up` reuses a template that is
already there. Rebuild the template and the runner:

    make test-vm-destroy
    make test-vm-up rebuild=1
WHY
fi
if [ "$no_kvm" = 1 ]; then
    cat >&2 <<'WHY'

There is no /dev/kvm in the runner: nested virtualization is off on the
host (cat /sys/module/kvm_intel/parameters/nested, or kvm_amd).
WHY
fi
[ "$missing" = 0 ] && [ "$no_kvm" = 0 ]
