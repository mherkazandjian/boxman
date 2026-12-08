"""
What ``VMStateDiffer.diff_vm`` returns for a VM with nothing to change.

Written for ``test_update_restart_opt_in.py`` (#164 C1);
``test_install_only_media.py`` uses it too.
"""


def _diff(**overrides):
    """A diff with nothing changed; override the parts a test cares about."""
    base = {
        'cpu_changed': False,
        'memory_changed': False,
        'max_vcpus_changed': False,
        'max_memory_changed': False,
        'new_disks': [],
        'resize_disks': [],
        'removed_disks': [],
        'refused_disk_removals': [],
        'unowned_disks': [],
        'disk_conflicts': [],
        'shared_folders_restart_pending': False,
        'new_cdroms': [],
        'removed_cdroms': [],
        'changed_cdroms': [],
        'new_shared_folders': [],
        'removed_shared_folders': [],
        'changed_shared_folders': [],
        'memballoon_changed': False,
        'memballoon_restart_pending': False,
        'actual_cpus': 2,
        'desired_cpus': 2,
        'actual_memory_mb': 2048,
        'desired_memory_mb': 2048,
        'desired_max_vcpus': None,
        'desired_max_memory_mb': None,
        'vm_state': 'running',
    }
    base.update(overrides)
    return base
