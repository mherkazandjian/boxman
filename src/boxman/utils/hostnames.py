import re


def hostname_or_key(vm_name: str, vm_info: dict):
    """
    The name a VM's ssh alias is built from: its ``hostname:``, else its key.

    An explicit ``hostname: null`` counts as absent. ``vm_info.get('hostname',
    vm_name)`` would return None for it, and two such VMs in one cluster
    would then share the alias ``<cluster>_None``.

    :param vm_name: the VM's key under ``vms:``
    :param vm_info: the VM's config block
    :return: the declared hostname as-is, or *vm_name*
    """
    declared = vm_info.get('hostname')
    return vm_name if declared is None else declared


def ssh_alias(cluster_name: str, vm_name: str, vm_info: dict) -> str:
    """
    A VM's ``Host`` alias in the generated ``ssh_config``.

    Everything that hands a VM to ssh -- ``env.sh``'s ``GATEWAYHOST``, the
    inventory's ``ansible_host``, ``boxman ssh``'s own key push -- names it by
    this, so that ``ssh -F ssh_config`` resolves it (#247).

    :param cluster_name: the VM's cluster
    :param vm_name: the VM's key under ``vms:``
    :param vm_info: the VM's config block
    :return: ``<cluster>_<hostname>``, the VM key standing in for an absent
        or null ``hostname:``
    """
    return f"{cluster_name}_{hostname_or_key(vm_name, vm_info)}"


#: One DNS label per RFC 1123: letters, digits and inner hyphens, 1-63 long.
_HOSTNAME_LABEL = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')

#: RFC 1123's limit on a whole name, dots included.
HOSTNAME_MAX_LENGTH = 253


def hostname_problem(value) -> str | None:
    """
    Say why *value* cannot be a guest's hostname, or return None if it can.

    A dotted value is taken as a fully qualified name and checked label by
    label; nothing is appended or stripped. Booleans and numbers are refused
    outright rather than stringified: YAML reads ``hostname: 101`` as an int
    and ``hostname: no`` as False, and neither is what the author meant.

    :param value: the candidate hostname, as read from the config
    :return: a phrase that completes "the hostname ..." , or None
    """
    if isinstance(value, bool):
        return f"must be a name, got the boolean {value!r}"
    if not isinstance(value, str):
        return (f"must be a name, got the {type(value).__name__} {value!r} "
                f"(quote it in the YAML)")
    if not value:
        return "must not be empty"
    if len(value) > HOSTNAME_MAX_LENGTH:
        return (f"is {len(value)} characters long; a hostname is at most "
                f"{HOSTNAME_MAX_LENGTH}")
    for label in value.split('.'):
        if not label:
            return (f"{value!r} has an empty label (a leading, trailing or "
                    f"doubled dot)")
        if len(label) > 63:
            return (f"{value!r} has a {len(label)}-character label; each "
                    f"dot-separated label is at most 63")
        # fullmatch, not match: the pattern's $ also matches just before a
        # trailing newline, which a YAML block scalar leaves in the value
        if not _HOSTNAME_LABEL.fullmatch(label):
            return (f"{value!r} has the label {label!r}; labels use letters, "
                    f"digits and inner hyphens only")
    return None
