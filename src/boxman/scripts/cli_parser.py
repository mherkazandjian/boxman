"""
Argparse parser construction for the boxman CLI.

Extracted from ``scripts/app.py`` in Phase 2.5 of the engineering
review plan to keep the argparse wiring separate
from the orchestration in ``main()``. The public surface is just
:func:`parse_args`, which returns the top-level
:class:`argparse.ArgumentParser` ready for ``.parse_known_args()``.
"""

from __future__ import annotations

import argparse
from argparse import RawTextHelpFormatter
from datetime import datetime, timezone

import boxman
from boxman.providers import PROVIDERS

#: Default snapshot name — current UTC timestamp formatted for display.
#: Evaluated at module-import time (same semantics as the original
#: module-level constant in app.py).
snap_name = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')

#: Providers boxman can target. Derived from the PROVIDERS registry so the
#: ``--provider`` choices stay in sync as providers are added/removed.
SUPPORTED_PROVIDERS = list(PROVIDERS)


def _prune_min_age(text: str) -> int:
    """``snapshot prune --min-age``: seconds, or ``30m``, ``1h``, ``2d``."""
    from boxman.providers.libvirt.snapshot_prune import parse_duration
    try:
        return parse_duration(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _prune_kinds(text: str) -> tuple[str, ...]:
    """``snapshot prune --kind``: ``overlay``, ``memory``, ``preserve``,
    comma-separated; the kinds of file they select."""
    from boxman.providers.libvirt.snapshot_prune import parse_kinds
    try:
        return parse_kinds(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            f"Boxman version {boxman.metadata.version}\n"
            "Declarative VM provisioning manager (libvirt / virtualbox providers)\n"
            "\n"
            "usage example\n"
            "\n"
            "   list\n"
            "       # list all projects that have been provisioned\n"
            "       $ boxman list\n"
            "\n"
            "   provision\n"
            "       # provision the configuration in the default config file (conf.yml)\n"
            "       $ boxman provision\n"
            "\n"
            "       # provision using the docker-compose runtime environment\n"
            "       $ boxman --runtime docker-compose provision\n"
            "\n"
            "   snapshot\n"
            "\n"
            "     list\n"
            "       # list snapshots\n"
            "       $ boxman snapshot list\n"
            "\n"
            "     delete\n"
            "       # delete snapshots\n"
            "       $ boxman snapshot delete\n"
            "\n"
            "     take\n"
            "       # snapshot all vms in the default config file\n"
            "       $ boxman snapshot take\n"
            "\n"
            "       # snapshot one or more vms\n"
            "       $ boxman snapshot take --vm=myvm1\n"
            "       $ boxman snapshot take --vm=myvm1,myvm2\n"
            "\n"
            "       # snapshot and set a name for the snapshot (all vms get the same snapshot name)\n"
            "       $ boxman snapshot take --name=mystate1\n"
            "\n"
            "       # overwrite a snapshot name that already exists (or whose\n"
            "       # files linger from a prior deletion)\n"
            "       $ boxman snapshot take --name=mystate1 --force\n"
            "\n"
            "     restore\n"
            "       # restore all vms in the default config file\n"
            "       $ boxman snapshot restore --name=mystate1\n"
            "\n"
            "       # restore one or more vms\n"
            "       $ boxman snapshot restore --vm=myvm1\n"
            "       $ boxman snapshot restore  --vm=myvm1,myvm2\n"
            "\n"
        ),
        formatter_class=RawTextHelpFormatter
    )

    parser.add_argument(
        '--conf',
        type=str,
        help='the name of the configuration file',
        dest='conf',
        default='conf.yml'
    )

    parser.add_argument(
        '--boxman-conf',
        type=str,
        help='the name of the boxman configuration file',
        dest='boxman_conf',
        default='~/.config/boxman/boxman.yml'
    )

    parser.add_argument(
        '--runtime',
        type=str,
        help=(
            'the runtime environment in which to execute provider commands.\n'
            'overrides the "runtime" setting in boxman.yml.\n'
            '  local          - run provider commands directly on the host (default)\n'
            '  docker         - run inside the boxman docker-compose container\n'
            '  docker-compose - alias for docker\n'
        ),
        dest='runtime',
        default=None,
        choices=['local', 'docker', 'docker-compose']
    )

    parser.add_argument(
        '--version',
        action='count',
        default=0,
        help='display the version and exit'
    )

    parser.add_argument(
        '-v', '--verbose',
        action='count',
        default=0,
        dest='verbose_global',
        help='increase output verbosity (repeatable: -v, -vv, -vvv). '
             'may also be given after the sub-command.'
    )

    # Shared options attached (via parents=[common]) to every sub-command so
    # that both `boxman -vv up` and `boxman up -vv` work. The distinct dest
    # `verbose` (vs the top-level `verbose_global`) keeps the two positions
    # from clobbering each other; resolve_verbosity() reconciles them.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '-v', '--verbose',
        action='count',
        default=0,
        dest='verbose',
        help='increase output verbosity (repeatable: -v, -vv, -vvv)'
    )
    common.add_argument(
        '-q', '--quiet',
        action='count',
        default=0,
        dest='quiet',
        help='minimal output: warnings and errors only'
    )

    # Shared parents for argument blocks repeated (identically) across
    # sub-commands — attach via parents=[common, <name>].
    vms_parent = argparse.ArgumentParser(add_help=False)
    vms_parent.add_argument(
        '--vms',
        type=str,
        help='the names of the vms as a csv list',
        dest='vms',
        default='all'
    )

    cluster_parent = argparse.ArgumentParser(add_help=False)
    cluster_parent.add_argument(
        '--cluster',
        type=str,
        default=None,
        dest='cluster',
        help='restrict to a single cluster (honoured for docker-compose clusters)'
    )

    cluster_env_parent = argparse.ArgumentParser(add_help=False)
    cluster_env_parent.add_argument(
        '--cluster',
        type=str,
        default=None,
        help='cluster name to scope the workspace environment to',
        dest='cluster'
    )

    force_parent = argparse.ArgumentParser(add_help=False)
    force_parent.add_argument(
        '--force',
        action='store_true',
        default=False,
        help='if VMs already exist, deprovision them first and then provision',
        dest='force'
    )

    rebuild_templates_parent = argparse.ArgumentParser(add_help=False)
    rebuild_templates_parent.add_argument(
        '--rebuild-templates',
        action='store_true',
        default=False,
        help='force-rebuild all templates (destroy and recreate) before provisioning',
        dest='rebuild_templates'
    )

    recreate_networks_parent = argparse.ArgumentParser(add_help=False)
    recreate_networks_parent.add_argument(
        '--recreate-networks',
        action='store_true',
        default=False,
        help=('apply network changes that libvirt cannot make in place '
              '(forward mode, ip address, netmask, mac, bridge name/stp/delay) '
              'by destroying and redefining the network; attached VMs are '
              'reconnected, by a reboot if their machine type cannot hot-plug'),
        dest='recreate_networks'
    )

    prune_networks_parent = argparse.ArgumentParser(add_help=False)
    prune_networks_parent.add_argument(
        '--prune-networks',
        action='store_true',
        default=False,
        help=('remove networks this project provisioned but no longer '
              'declares in conf.yml; without it they are only reported. '
              'A network with guests still attached is never removed'),
        dest='prune_networks'
    )

    subparsers = parser.add_subparsers(help="sub-commands for boxman")

    #
    # sub parser for importing images
    #
    parser_import_image = subparsers.add_parser('import-image', parents=[common], help='import an image')
    parser_import_image.set_defaults(handler='import_image')

    parser_import_image.add_argument(
        '--uri',
        type=str,
        help='the URI of the manifest of the image to import',
        dest='manifest_uri',
        required=True
    )

    parser_import_image.add_argument(
        '--name',
        type=str,
        help='the name to assign to the imported vm',
        dest='vm_name',
        required=False    # the default is used from the manifest
    )

    parser_import_image.add_argument(
        '--directory',
        type=str,
        help='the directory to download/extract the image into',
        dest='vm_dir',
        required=False
    )

    parser_import_image.add_argument(
        '--provider',
        type=str,
        help=(
            'the provider to import the image into '
            f'(one of: {", ".join(SUPPORTED_PROVIDERS)}; '
            'default: inferred from the image manifest)'
        ),
        dest='provider',
        required=False,
        choices=SUPPORTED_PROVIDERS)

    #
    # sub parser for the 'image' subcommand (OCI registry image operations)
    #
    parser_image = subparsers.add_parser(
        'image', parents=[common],
        help='OCI registry image operations (push, ...)')
    subparsers_image = parser_image.add_subparsers(help='sub-commands for boxman image')

    #
    # sub parser for the 'image push' subsubcommand
    #
    parser_image_push = subparsers_image.add_parser(
        'push', parents=[common],
        help='push a qcow2 image (and optional metadata) to an OCI registry')
    parser_image_push.set_defaults(handler='push_image')
    parser_image_push.add_argument(
        'image_ref',
        type=str,
        help='OCI image reference (e.g. registry.example.com/repo:tag)'
    )
    parser_image_push.add_argument(
        '--qcow2',
        type=str,
        help='path to the qcow2 disk image file to push',
        dest='qcow2',
        required=True
    )
    parser_image_push.add_argument(
        '--metadata',
        type=str,
        help='optional path to a vmimage.json metadata file',
        dest='metadata',
        required=False
    )

    #
    # sub parser for the 'image inspect' subsubcommand
    #
    parser_image_inspect = subparsers_image.add_parser(
        'inspect', parents=[common],
        help='inspect an OCI image reference (manifest + vmimage.json metadata)')
    parser_image_inspect.set_defaults(handler='inspect_image')
    parser_image_inspect.add_argument(
        'image_ref',
        type=str,
        help='OCI image reference (e.g. oci://registry.example.com/repo:tag)'
    )

    #
    # sub parser for creating templates from cloud images
    #
    parser_create_templates = subparsers.add_parser(
        'create-templates', parents=[common],
        help='create template VMs from cloud images using cloud-init')
    parser_create_templates.set_defaults(handler='create_templates')
    parser_create_templates.add_argument(
        '--templates',
        type=str,
        help='comma-separated list of template keys to create (default: all)',
        dest='template_names',
        default=None
    )
    parser_create_templates.add_argument(
        '--force',
        action='store_true',
        default=False,
        help='force creation even if VM already exists',
        dest='force'
    )

    #
    # sub parser for listing the registered projects
    #
    parser_list = subparsers.add_parser('list', parents=[common], help='list all registered projects')
    parser_list.set_defaults(handler='list_projects')

    list_format_group = parser_list.add_mutually_exclusive_group()
    list_format_group.add_argument(
        '--pretty', '-p',
        type=str,
        nargs='?',
        const='plain',
        default=None,
        choices=['plain', 'table'],
        help='display in a human-readable format without logger prefixes (plain or table)',
        dest='pretty'
    )
    list_format_group.add_argument(
        '--json',
        action='store_true',
        default=False,
        help='output the project list as JSON',
        dest='json'
    )

    parser_list.add_argument(
        '--color',
        type=str,
        default='yes',
        choices=['yes', 'no'],
        help='enable or disable colored output (default: yes)',
        dest='color'
    )

    #
    # sub parser for provisioning a configuration
    #
    parser_prov = subparsers.add_parser('provision', parents=[common, force_parent, rebuild_templates_parent], help='provision a configuration')
    parser_prov.set_defaults(handler='provision')
    parser_prov.add_argument(
        '--docker-compose',
        action='store_true',
        default=False,
        help='provision using the docker-compose setup',
        dest='docker_compose'
    )

    #
    # sub parser for the 'up' subcommand
    #
    parser_up = subparsers.add_parser(
        'up', parents=[common, force_parent, rebuild_templates_parent,
                       recreate_networks_parent, prune_networks_parent],
        help='bring up the infrastructure: provision if not created, start if powered off')
    parser_up.set_defaults(handler='up')
    parser_up.add_argument(
        '--docker-compose',
        action='store_true',
        default=False,
        help='use the docker-compose setup',
        dest='docker_compose'
    )
    parser_up.add_argument(
        '--yes', '-y',
        action='store_true',
        default=False,
        help='skip the confirmation prompt for recreating a network',
        dest='yes'
    )

    #
    # sub parser for the 'update' subcommand
    #
    parser_update = subparsers.add_parser(
        'update', parents=[common, recreate_networks_parent],
        help='apply config changes to already-provisioned VMs (CPU, memory, disks, add/remove VMs)')
    parser_update.set_defaults(handler='update')
    parser_update.add_argument(
        '--dry-run',
        action='store_true',
        default=False,
        help='show what would change without applying modifications',
        dest='dry_run'
    )
    parser_update.add_argument(
        '--docker-compose',
        action='store_true',
        default=False,
        help='use the docker-compose setup',
        dest='docker_compose'
    )
    parser_update.add_argument(
        '--yes', '-y',
        action='store_true',
        default=False,
        help='skip confirmation prompt for VM removal',
        dest='yes'
    )
    parser_update.add_argument(
        '--restart',
        action='store_true',
        default=False,
        help=(
            'allow restarting running VMs when a change cannot be applied '
            'live (raising a vCPU/memory ceiling, some shared-folder and '
            'memballoon changes). Without this, such changes are written to '
            'the persistent config and the VM is reported as needing a '
            'restart. --yes does not imply this.'
        ),
        dest='restart'
    )
    parser_update.add_argument(
        '--force-restart',
        action='store_true',
        default=False,
        help=(
            'implies --restart, and restarts a VM even while its install is '
            'not known to be done (install-only media still attached), '
            'which --restart skips. Declaring the install done first '
            '(boxman control finish-install) is the safer way.'
        ),
        dest='force_restart'
    )

    #
    # sub parser for the 'down' subcommand
    #
    parser_down = subparsers.add_parser(
        'down', parents=[common],
        help='bring down the infrastructure: save or suspend the state of all VMs')
    parser_down.set_defaults(handler='down')
    parser_down.add_argument(
        '--suspend',
        action='store_true',
        default=False,
        help='suspend (pause) VMs instead of saving their state to disk',
        dest='suspend'
    )

    #
    # sub parser for destroying the runtime environment
    #
    parser_destroy_rt = subparsers.add_parser(
        'destroy-runtime', parents=[common],
        help='destroy the docker-compose runtime environment and clean up .boxman')
    parser_destroy_rt.add_argument(
        '--auto-accept', '-y', action='store_true', default=False,
        help='skip the confirmation prompt and proceed immediately')
    parser_destroy_rt.set_defaults(handler='destroy_runtime')

    #
    # sub parser for the full-teardown 'destroy' command
    #
    parser_destroy = subparsers.add_parser(
        'destroy', parents=[common],
        help=('nuke everything provisioned by this config: VMs, networks, '
              'generated files, the docker runtime (if used) and the '
              'workspace workdir. Prompts [y/N] unless -y is given.'))
    parser_destroy.add_argument(
        '--auto-accept', '-y', action='store_true', default=False,
        help='skip the confirmation prompt and proceed immediately')
    parser_destroy.add_argument(
        '--templates', action='store_true', default=False,
        help=('also remove template workdirs (~/boxman-templates by '
              'default, or a per-template workdir override). Off by '
              'default because templates are often shared across projects.'))
    parser_destroy.set_defaults(handler='destroy')

    #
    # sub parser for deprovisioning a configuration
    #
    parser_deprov = subparsers.add_parser('deprovision', parents=[common], help='deprovision a configuration')
    parser_deprov.set_defaults(handler='deprovision')
    parser_deprov.add_argument(
        '--docker-compose',
        action='store_true',
        default=False,
        help='deprovision using the docker-compose setup',
        dest='docker_compose'
    )
    parser_deprov.add_argument(
        '--cleanup',
        action='store_true',
        default=False,
        help='also remove provisioned files, SSH keys, and empty directories',
        dest='cleanup'
    )

    #
    # sub parser for the 'snapshot' subcommand
    #
    parser_snap = subparsers.add_parser('snapshot', parents=[common], help='manage snapshots the state of the vms')

    subparsers_snap = parser_snap.add_subparsers(
        help="sub-commands for boxman snapshot")

    #
    # sub parser for the 'snapshot take' subsubcommand
    #
    parser_snap_take = subparsers_snap.add_parser('take', parents=[common, vms_parent], help='take a snapshot')
    parser_snap_take.set_defaults(handler='snapshot_take')
    parser_snap_take.add_argument(
        '--cluster',
        type=str,
        default=None,
        dest='cluster',
        help='restrict the snapshot to a single cluster',
    )
    parser_snap_take.add_argument(
        '--name',
        type=str,
        help='the name of the snapshot',
        dest='snapshot_name',
        default=snap_name
    )
    parser_snap_take.add_argument(
        "--description",
        '-m',
        type=str,
        help='the description of the snapshot',
        dest='snapshot_descr',
        default=f'boxman snapshot {snap_name}'
    )
    parser_snap_take.add_argument(
        '--compress-memory',
        action='store_true',
        dest='compress_memory',
        help='zstd-compress the memory .raw file after the snapshot is '
             'created (decompressed transparently on restore)',
    )
    parser_snap_take.add_argument(
        '--memory-compress-level',
        type=int,
        default=3,
        dest='memory_compress_level',
        help='zstd compression level (default 3 — sweet spot)',
    )
    parser_snap_take.add_argument(
        '--force', '--overwrite', '--replace',
        action='store_true',
        dest='force',
        help='if a snapshot named --name already exists (or leftover '
             'overlay/memory files from a prior deletion remain), remove '
             'it/them first and re-take, instead of failing with a name '
             'collision (aliases: --overwrite, --replace)',
    )

    #
    # sub parser for the 'snapshot list' subsubcommand
    #
    parser_snap_list = subparsers_snap.add_parser('list', parents=[common, vms_parent], help='list snapshots')
    parser_snap_list.set_defaults(handler='snapshot_list')

    #
    # sub parser for the 'snapshot log' subsubcommand
    #
    parser_snap_log = subparsers_snap.add_parser(
        'log', parents=[common, vms_parent],
        help='git-log-style aggregated snapshot view across all vms')
    parser_snap_log.set_defaults(handler='snapshot_log')
    parser_snap_log.add_argument(
        '-n', '--max',
        type=int,
        default=None,
        dest='max_count',
        help='show at most N entries (newest first; pair with --reverse '
             'for the oldest N)',
    )
    parser_snap_log.add_argument(
        '--json',
        action='store_true',
        dest='as_json',
        help='emit machine-readable JSON instead of the text table',
    )
    parser_snap_log.add_argument(
        '--reverse',
        action='store_true',
        dest='reverse',
        help='oldest first',
    )
    parser_snap_log.add_argument(
        '--no-graph',
        action='store_true',
        dest='no_graph',
        help='suppress the leftmost graph column (useful for piping)',
    )

    #
    # sub parser for the 'snapshot restore' subsubcommand
    #
    parser_snap_restore = subparsers_snap.add_parser('restore', parents=[common, vms_parent], help='restore the state of vms from snapshot')
    parser_snap_restore.set_defaults(handler='snapshot_restore')
    parser_snap_restore.add_argument(
        '--cluster',
        type=str,
        default=None,
        dest='cluster',
        help='restrict the restore to a single cluster',
    )
    parser_snap_restore.add_argument(
        '--name',
        type=str,
        help='the name of the snapshot',
        dest='snapshot_name',
        default=None
    )

    #
    # sub parser for the 'snapshot delete' subsubcommand
    #
    parser_snap_delete = subparsers_snap.add_parser('delete', parents=[common, vms_parent], help='delete a snapshot')
    parser_snap_delete.set_defaults(handler='snapshot_delete')
    parser_snap_delete.add_argument(
        '--cluster',
        type=str,
        default=None,
        dest='cluster',
        help='restrict the delete to a single cluster',
    )
    parser_snap_delete.add_argument(
        '--name',
        type=str,
        help='the name of the snapshot',
        dest='snapshot_name',
        default=None
    )

    #
    # sub parser for the 'snapshot collapse' subsubcommand
    #
    parser_snap_collapse = subparsers_snap.add_parser(
        'collapse', parents=[common, vms_parent],
        help='merge snapshots newer than --to into the live head '
             '(target snapshot remains revertable)')
    parser_snap_collapse.set_defaults(handler='snapshot_collapse')
    parser_snap_collapse.add_argument(
        '--to',
        type=str,
        required=True,
        dest='target',
        help='oldest snapshot to keep revertable; everything between '
             'this and the live head is merged into the head and dropped '
             '(refused while another branch is built on it)',
    )
    parser_snap_collapse.add_argument(
        '--no-shutdown',
        action='store_true',
        dest='no_shutdown',
        help='skip running VMs instead of auto-shutting them down '
             '(rebase requires the VM offline)',
    )
    parser_snap_collapse.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
        help='print what would be merged; no writes',
    )
    parser_snap_collapse.add_argument(
        '-y', '--yes',
        action='store_true',
        dest='yes',
        help='skip the destructive-action confirmation prompt',
    )

    #
    # sub parser for the 'snapshot prune' subsubcommand
    #
    parser_snap_prune = subparsers_snap.add_parser(
        'prune', parents=[common, vms_parent],
        formatter_class=RawTextHelpFormatter,
        help='remove the snapshot files nothing records or uses any more',
        description=(
            "List the files snapshots of the vms left behind that no\n"
            "snapshot records and no domain uses any more: overlays a\n"
            "restore put back, a revert's or a collapse's leftovers, memory\n"
            "images, and the .preserve backups of an interrupted restore.\n"
            "Each is removable, kept (with the reason) or unknown. The\n"
            "directories scanned are each cluster's workdir and its\n"
            "disk_snapshot_dir and memory_snapshot_dir, as set now and\n"
            "before; never the image cache or a directory holding an ISO\n"
            "a domain uses.\n"
            "\n"
            "Then it removes the removable ones, after a prompt that lists\n"
            "them (-y skips it), each only while it is still the file\n"
            "listed, newest layer first. Without a PATH it also removes the\n"
            "overlays of CD-ROM images the vms' restores left for later, as\n"
            "`snapshot take` does. Given PATHs, only those, all or nothing.\n"
            "--min-age 0 also counts what a snapshot command running right\n"
            "now may still need: use it only while none runs.\n"
            "\n"
            "It exits 2 when a scan fails (after listing every file as\n"
            "unknown), when a PATH is not removable, or when a removal\n"
            "fails (after the others)."),
    )
    parser_snap_prune.set_defaults(handler='snapshot_prune')
    parser_snap_prune.add_argument(
        'paths',
        nargs='*',
        metavar='PATH',
        help='remove only these files, all or nothing',
    )
    parser_snap_prune.add_argument(
        '--cluster',
        type=str,
        default=None,
        dest='cluster',
        help='restrict to a single cluster',
    )
    parser_snap_prune.add_argument(
        '--kind',
        type=_prune_kinds,
        default=None,
        dest='kinds',
        metavar='KIND[,KIND]',
        help='overlay, memory and/or preserve (default: all three)',
    )
    parser_snap_prune.add_argument(
        '--min-age',
        type=_prune_min_age,
        default=3600,
        dest='min_age',
        metavar='AGE',
        help='list a file as removable only once it has not changed for\n'
             'this long: seconds, or 30m, 1h, 2d (default 1h; 0 allowed)',
    )
    parser_snap_prune.add_argument(
        '--all',
        action='store_true',
        dest='show_all',
        help='also list the files a snapshot records or a domain uses',
    )
    parser_snap_prune.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
        help='list what would be removed; change nothing',
    )
    parser_snap_prune.add_argument(
        '-y', '--yes',
        action='store_true',
        dest='yes',
        help='skip the confirmation prompt',
    )

    #
    # sub parser for the top-level 'restore' subcommand
    # (shortcut for 'snapshot restore' with no --name: restores the latest snapshot)
    #
    parser_restore = subparsers.add_parser(
        'restore', parents=[common],
        help='restore all VMs to their latest snapshot')
    parser_restore.set_defaults(handler='snapshot_restore', snapshot_name=None)

    #
    # sub parser for the 'storage' subcommand
    #
    parser_storage = subparsers.add_parser(
        'storage', parents=[common], help='inspect and reclaim qcow2 disk space')

    subparsers_storage = parser_storage.add_subparsers(
        help='sub-commands for boxman storage')

    #
    # sub parser for the 'storage df' subsubcommand
    #
    parser_storage_df = subparsers_storage.add_parser(
        'df', parents=[common, vms_parent], help='show per-vm disk usage and reclaim estimate')
    parser_storage_df.set_defaults(handler='storage_df')

    #
    # sub parser for the 'storage trim' subsubcommand
    #
    parser_storage_trim = subparsers_storage.add_parser(
        'trim', parents=[common, vms_parent],
        help='run fstrim inside running guests via qemu-guest-agent')
    parser_storage_trim.set_defaults(handler='storage_trim')
    parser_storage_trim.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
        help='print what would be done; do not run fstrim',
    )

    #
    # sub parser for the 'storage compact' subsubcommand
    #
    parser_storage_compact = subparsers_storage.add_parser(
        'compact', parents=[common, vms_parent],
        help='reclaim qcow2 space (sparsify or qemu-img convert)')
    parser_storage_compact.set_defaults(handler='storage_compact')
    parser_storage_compact.add_argument(
        '--method',
        choices=['auto', 'sparsify', 'convert', 'convert-compressed'],
        default='auto',
        dest='method',
        help='compaction method (auto picks sparsify when snapshots exist, '
             'convert otherwise)',
    )
    parser_storage_compact.add_argument(
        '--no-shutdown',
        action='store_true',
        dest='no_shutdown',
        help='do not auto-shutdown running vms; skip them instead',
    )
    parser_storage_compact.add_argument(
        '--drop-snapshots',
        action='store_true',
        dest='drop_snapshots',
        help='allow chain-flattening methods (convert/convert-compressed) '
             'when snapshots exist',
    )
    parser_storage_compact.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
        help='print before/after estimates; do not write',
    )

    #
    # sub parser for the 'storage optimize' subsubcommand
    #
    parser_storage_optimize = subparsers_storage.add_parser(
        'optimize', parents=[common, vms_parent],
        help='trim guests then compact qcow2 files (orchestrator)')
    parser_storage_optimize.set_defaults(handler='storage_optimize')
    parser_storage_optimize.add_argument(
        '--method',
        choices=['auto', 'sparsify', 'convert', 'convert-compressed'],
        default='auto',
        dest='method',
    )
    parser_storage_optimize.add_argument(
        '--skip-trim',
        action='store_true',
        dest='skip_trim',
        help='skip the guest-side fstrim phase',
    )
    parser_storage_optimize.add_argument(
        '--skip-compact',
        action='store_true',
        dest='skip_compact',
        help='skip the host-side qcow2 compact phase',
    )
    parser_storage_optimize.add_argument(
        '--no-shutdown',
        action='store_true',
        dest='no_shutdown',
        help='do not auto-shutdown running vms during compact',
    )
    parser_storage_optimize.add_argument(
        '--drop-snapshots',
        action='store_true',
        dest='drop_snapshots',
    )
    parser_storage_optimize.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
    )

    #
    # sub parser for the 'storage compress-snapshots' subsubcommand
    #
    parser_storage_compress = subparsers_storage.add_parser(
        'compress-snapshots', parents=[common, vms_parent],
        help='zstd-compress (or decompress) snapshot memory .raw files')
    parser_storage_compress.set_defaults(
        handler='storage_compress_snapshots')
    parser_storage_compress.add_argument(
        '--level',
        type=int,
        default=3,
        dest='level',
        help='zstd compression level (default 3)',
    )
    parser_storage_compress.add_argument(
        '--decompress',
        action='store_true',
        dest='decompress',
        help='decompress .raw.zst back to .raw instead of compressing',
    )

    #
    # sub parser for the 'storage pools' subsubcommand
    #
    parser_storage_pools = subparsers_storage.add_parser(
        'pools', parents=[common],
        formatter_class=RawTextHelpFormatter,
        help="list libvirt's storage pools, and remove the ones left on "
             "directories that are gone",
        description=(
            "List libvirt's storage pools: state, autostart, target, whether\n"
            "the target is there, gone or unknown (cannot be told), and a\n"
            "note (a workdir of this project, a bprj__ name, the domains\n"
            "using it). Works without a conf.yml, on boxman.yml's libvirt\n"
            "provider and the local runtime; under the docker runtime, run\n"
            "it beside the project's conf.yml.\n"
            "\n"
            "--prune stops and undefines a directory pool whose target is\n"
            "gone and that no domain uses; it never deletes anything on\n"
            "disk. A target on an NFS export that is not mounted reads as\n"
            "gone: mount it first, or give --prune the names of only the\n"
            "pools to remove."),
    )
    parser_storage_pools.set_defaults(handler='storage_pools')
    pools_which = parser_storage_pools.add_mutually_exclusive_group()
    pools_which.add_argument(
        '--stale',
        action='store_true',
        dest='stale',
        help='list only the directory pools whose target is gone',
    )
    pools_which.add_argument(
        '--prune',
        nargs='*',
        metavar='POOL',
        dest='prune',
        default=None,
        help='remove the stale pools (every one, or only the POOLs named)\n'
             'after a prompt that lists them',
    )
    parser_storage_pools.add_argument(
        '--dry-run',
        action='store_true',
        dest='dry_run',
        help='with --prune: list what would be removed; change nothing',
    )
    parser_storage_pools.add_argument(
        '-y', '--yes',
        action='store_true',
        dest='yes',
        help='with --prune: skip the confirmation prompt',
    )

    #
    # sub parser for the 'control' subcommand
    #
    parser_ctrl = subparsers.add_parser('control', parents=[common], help='control the state of vms')

    subparsers_ctrl = parser_ctrl.add_subparsers(
        help="sub-commands for boxman control")

    #
    # sub parser for the 'control suspend' subsubcommand
    #
    parser_ctrl_suspend = subparsers_ctrl.add_parser('suspend', parents=[common, vms_parent, cluster_parent], help='suspend vms')
    parser_ctrl_suspend.set_defaults(handler='suspend_vm')

    #
    # sub parser for the 'control resume' subsubcommand
    #
    parser_ctrl_resume = subparsers_ctrl.add_parser('resume', parents=[common, vms_parent, cluster_parent], help='resume vms')
    parser_ctrl_resume.set_defaults(handler='resume_vm')

    #
    # sub parser for the 'control save' subsubcommand
    #
    parser_ctrl_save = subparsers_ctrl.add_parser(
        'save', parents=[common, vms_parent, cluster_parent],
        help='save the state of vms to disk (libvirt managed save, restored '
             'automatically by the next up/start)')
    parser_ctrl_save.set_defaults(handler='save_vm')

    #
    # sub parser for the 'control start' subsubcommand
    #
    #
    # sub parser for the 'control finish-install' subsubcommand
    #
    parser_ctrl_finish = subparsers_ctrl.add_parser(
        'finish-install', parents=[common, vms_parent, cluster_parent],
        help='declare the install of ISO-boot vms done: eject their '
             'install-only media now, whatever the guest agent says (for a '
             'guest that runs no agent)')
    parser_ctrl_finish.set_defaults(handler='finish_install')
    parser_ctrl_finish.add_argument(
        '--dry-run',
        action='store_true',
        default=False,
        help='show what would be ejected without ejecting it',
        dest='dry_run'
    )

    parser_ctrl_start = subparsers_ctrl.add_parser('start', parents=[common, vms_parent, cluster_parent], help='start the vms')
    parser_ctrl_start.set_defaults(handler='start_vm')
    parser_ctrl_start.add_argument(
        '--restore',
        action='store_true',
        default=False,
        help='(deprecated) restore the saved state before starting. Managed saves are '
             'restored automatically without this flag; pass it to apply an '
             'external <workdir>/<vm>.save left by an older boxman, which up '
             'refuses to use on its own',
        dest='restore'
    )

    #
    # sub parser for the 'run' subcommand
    #
    parser_run = subparsers.add_parser(
        'run', parents=[common, cluster_env_parent],
        help='run tasks with the workspace environment loaded',
        description=(
            "Run named tasks or ad-hoc commands with environment variables\n"
            "loaded from the workspace env file (env.sh).\n"
            "\n"
            "examples:\n"
            "    # list available tasks\n"
            "    $ boxman run --list\n"
            "\n"
            "    # run a named task\n"
            "    $ boxman run ping\n"
            "\n"
            "    # run a task with extra arguments\n"
            "    $ boxman run site -- --limit foo --tags=bar\n"
            "\n"
            "    # run an ad-hoc command with the workspace env loaded\n"
            "    $ boxman run --cmd 'ansible all -m ping'\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_run.set_defaults(handler='run_task')

    parser_run.add_argument(
        'task_name',
        type=str,
        nargs='?',
        default=None,
        help='name of the task to run (defined in conf.yml tasks section)'
    )
    parser_run.add_argument(
        'extra_args',
        nargs='*',
        default=[],
        help='extra arguments passed to the task command'
    )
    parser_run.add_argument(
        '--list', '-l',
        action='store_true',
        default=False,
        help='list available tasks',
        dest='list_tasks'
    )
    parser_run.add_argument(
        '--cmd',
        type=str,
        default=None,
        help='run an ad-hoc command with the workspace environment loaded',
        dest='cmd'
    )
    parser_run.add_argument(
        '--ansible-flags',
        type=str,
        default=None,
        help='flags passed to ansible for --cmd',
        dest='ansible_flags'
    )

    # ── ps ───────────────────────────────────────────────────────────
    parser_ps = subparsers.add_parser(
        'ps', parents=[common],
        help='show the state of VMs in the project',
        description=(
            "Display the current state of all VMs defined in the project\n"
            "configuration.\n"
            "\n"
            "examples:\n"
            "    $ boxman ps\n"
            "    $ boxman ps -p   # include provider-specific info (virsh Id, virsh Name)\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_ps.set_defaults(handler='ps')
    parser_ps.add_argument(
        '-p',
        action='store_true',
        default=False,
        help='show provider-specific information (virsh Id, virsh Name)',
        dest='provider_info'
    )
    parser_ps.add_argument(
        '--json',
        action='store_true',
        default=False,
        help='output as JSON instead of a table',
        dest='json'
    )

    # ── conf ─────────────────────────────────────────────────────────
    parser_conf = subparsers.add_parser(
        'conf', parents=[common],
        help='show the effective configuration',
        description=(
            "Display the effective merged configuration that boxman will use.\n"
            "\n"
            "Shows the merged provider config (defaults + boxman.yml + conf.yml)\n"
            "and the rendered project config (conf.rendered.yml).\n"
            "\n"
            "examples:\n"
            "    $ boxman conf\n"
            "    $ boxman conf --json\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_conf.set_defaults(handler='show_conf')
    parser_conf.add_argument(
        '--json',
        action='store_true',
        default=False,
        help='output as JSON',
        dest='json'
    )

    # ── ssh ──────────────────────────────────────────────────────────
    parser_ssh = subparsers.add_parser(
        'ssh', parents=[common, cluster_env_parent],
        help='ssh into a VM',
        description=(
            "Open an interactive SSH session to a VM.\n"
            "\n"
            "Defaults to the gateway host (first VM) when no name is given.\n"
            "\n"
            "examples:\n"
            "    $ boxman ssh\n"
            "    $ boxman ssh cluster_1_node02\n"
            "    $ boxman ssh node02\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_ssh.set_defaults(handler='ssh_session')

    parser_ssh.add_argument(
        'vm_name',
        type=str,
        nargs='?',
        default=None,
        help='VM name to ssh into (default: gateway host)'
    )

    # ── exec ─────────────────────────────────────────────────────────
    parser_exec = subparsers.add_parser(
        'exec',
        help='exec into a docker-compose container',
        description=(
            "Run a command in (or open an interactive shell on) a\n"
            "docker-compose container, via `docker compose exec`.\n"
            "\n"
            "Target is <cluster>.<box>. With no command an interactive\n"
            "shell (default: sh) is opened; a trailing command after `--`\n"
            "runs non-interactively. Use `ssh` for libvirt VMs.\n"
            "\n"
            "examples:\n"
            "    $ boxman exec services.web\n"
            "    $ boxman exec services.web --shell bash\n"
            "    $ boxman exec services.cache -- redis-cli ping\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_exec.set_defaults(handler='exec_container')
    parser_exec.add_argument(
        'target',
        type=str,
        help='container to exec into, as <cluster>.<box>'
    )
    parser_exec.add_argument(
        '--shell',
        type=str,
        default=None,
        help='interactive shell to open when no command is given (default: sh)'
    )
    parser_exec.add_argument(
        'cmd',
        nargs='*',
        help='command to run non-interactively (put it after `--` if it has '
             'its own flags, e.g. `-- ls -la`)'
    )

    # ── pxe-boot ─────────────────────────────────────────────────────
    parser_pxe = subparsers.add_parser(
        'pxe-boot', parents=[common],
        help='set a VM to network-boot and optionally wait for SSH',
        description=(
            "Set a VM's boot order to [network, hd], start it, and\n"
            "optionally poll for SSH availability after PXE provisioning.\n"
            "\n"
            "Requires a Cobbler (or compatible) PXE provisioning server on\n"
            "the same libvirt network as the VM.\n"
            "\n"
            "examples:\n"
            "    # Boot from network, don't wait\n"
            "    $ boxman pxe-boot --vm pxe-test01\n"
            "\n"
            "    # Boot from network and wait for SSH, then restore boot order\n"
            "    $ boxman pxe-boot --vm pxe-test01 --expected-ip 192.168.123.50 "
            "--restore-after\n"
        ),
        formatter_class=RawTextHelpFormatter
    )
    parser_pxe.set_defaults(handler='pxe_boot')
    parser_pxe.add_argument(
        '--vm',
        type=str,
        required=True,
        help='full domain name of the VM to PXE boot',
        dest='vm'
    )
    parser_pxe.add_argument(
        '--expected-ip',
        type=str,
        default=None,
        help='IP address to poll for SSH after the OS is installed',
        dest='expected_ip'
    )
    parser_pxe.add_argument(
        '--wait-timeout',
        type=int,
        default=600,
        help='maximum seconds to wait for SSH (default: 600)',
        dest='wait_timeout'
    )
    parser_pxe.add_argument(
        '--restore-after',
        action='store_true',
        default=False,
        help='restore boot order to [hd] after SSH becomes available',
        dest='restore_after'
    )

    # ── netlab (containerlab) ────────────────────────────────────────
    parser_netlab = subparsers.add_parser(
        'netlab', parents=[common],
        help='manage the containerlab network-gear topology',
        description=(
            "Drive the containerlab lab declared under the 'containerlab:'\n"
            "block in conf.yml. Useful for tearing the lab down and bringing\n"
            "it back up without re-provisioning libvirt VMs.\n"
            "\n"
            "examples:\n"
            "    $ boxman netlab deploy\n"
            "    $ boxman netlab destroy\n"
            "    $ boxman netlab inspect\n"
            "    $ boxman netlab ssh sw1\n"
            "    $ $(boxman netlab ssh sw1)    # drop into the vendor CLI\n"
        ),
        formatter_class=RawTextHelpFormatter,
    )
    subparsers_netlab = parser_netlab.add_subparsers(
        help="sub-commands for boxman netlab")

    parser_netlab_deploy = subparsers_netlab.add_parser(
        'deploy', parents=[common], help='render topology and deploy the containerlab lab')
    parser_netlab_deploy.set_defaults(handler='netlab_deploy')

    parser_netlab_destroy = subparsers_netlab.add_parser(
        'destroy', parents=[common], help='tear down the containerlab lab (leaves VMs alone)')
    parser_netlab_destroy.set_defaults(handler='netlab_destroy')

    parser_netlab_inspect = subparsers_netlab.add_parser(
        'inspect', parents=[common], help='print containerlab inspect --format json')
    parser_netlab_inspect.set_defaults(handler='netlab_inspect')

    parser_netlab_ssh = subparsers_netlab.add_parser(
        'ssh', parents=[common],
        help='print the ssh command for a lab node (e.g. $(boxman netlab ssh sw1))'
    )
    parser_netlab_ssh.set_defaults(handler='netlab_ssh')
    parser_netlab_ssh.add_argument(
        'node',
        type=str,
        help='lab node name as declared in containerlab.topology.nodes',
    )
    parser_netlab_ssh.add_argument(
        '--user',
        type=str,
        default=None,
        help='override the ssh user (default: node login-user or "admin")',
        dest='user',
    )

    return parser


def resolve_verbosity(args):
    """Effective -v count from either flag position, with a BOXMAN_VERBOSITY
    env fallback when no flag was given. -q is handled separately by the caller."""
    import os
    count = max(
        getattr(args, 'verbose_global', 0) or 0,
        getattr(args, 'verbose', 0) or 0,
    )
    if count == 0:
        env = os.environ.get('BOXMAN_VERBOSITY', '')
        if env.strip().isdigit():
            count = int(env.strip())
    return count
