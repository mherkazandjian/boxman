"""
Utility for sourcing shell environment files (.sh) and capturing exported variables.

This allows boxman to load environment files (like env.sh) that set variables
such as INVENTORY, SSH_CONFIG, GATEWAYHOST, etc., and make them available
for task execution.
"""

import os
import shlex
import subprocess

from boxman import log
from boxman.exceptions import ConfigError


def workspace_file_path(path: str, workspace_path: str | None) -> str:
    """
    Where a file ``workspace:`` names is -- ``env_file``, ``inventory``,
    ``ansible_config``: ``~`` expanded, a relative path under
    ``workspace.path``, made absolute with ``..`` folded as written. boxman
    writes its generated file there, and ``ssh`` and ``run`` source
    ``env_file`` there, wherever they are started. A relative
    ``workspace.path`` is under the current directory, as boxman writes it;
    without one, so is a relative *path*.

    With no *workspace_path* it is also the spelling of ``workspace.path``
    and of each cluster's ``workdir`` themselves, which the config load
    gives them (``_settle_workdir_spellings``): every root a path is
    resolved under here, or by :func:`files_key_path`, is already absolute,
    with ``..`` folded as written and not through a symlink.
    """
    path = os.path.expanduser(path)
    if workspace_path:
        path = os.path.join(os.path.expanduser(workspace_path), path)
    return os.path.abspath(path)


def files_key_path(key: str, rootdir: str | None = None) -> str:
    """
    Where a ``files:`` key is: joined to *rootdir* (``workspace.path`` or a
    cluster's ``workdir``) as written, then ``~`` expanded, so only a ``~``
    that starts *rootdir* is; with no *rootdir*, the key itself. Every reader
    and writer of a key asks this, so all of them mean one file. A path
    ``workspace:`` names is :func:`workspace_file_path`'s instead.
    """
    path = os.path.join(rootdir, key) if rootdir else key
    return os.path.normpath(os.path.expanduser(path))


def shell_assignments(text: str) -> dict[str, str]:
    """
    The ``NAME=value`` words that start each line of the shell file *text*
    (after an ``export``), as written: quotes taken off, nothing expanded,
    a ``;`` or ``&&`` a word of its own. The last one of a name wins.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            continue
        if words[:1] == ["export"]:
            words = words[1:]
        for word in words:
            name, equals, value = word.partition("=")
            if not (equals and name.isidentifier() and name.isascii()):
                break
            found[name] = value
    return found

#: the paths boxman's env file names, under ``workspace.path``
_OWN_PATHS = ("INVENTORY", "SSH_CONFIG", "ANSIBLE_CONFIG")


def _resolve_own_paths(env_file: str, env_vars: dict[str, str],
                       workspace_path: str | None) -> None:
    """
    Each of :data:`_OWN_PATHS` that *env_file* assigns (its text,
    :func:`shell_assignments`) and that is relative as the process will see
    it, made absolute where boxman writes the file it names
    (:func:`workspace_file_path`) under *workspace_path*, in *env_vars*: a
    task, or ``ssh``, run in
    another folder reaches it. ``ANSIBLE_INVENTORY`` and the ``-F`` of
    ``ANSIBLE_SSH_ARGS`` follow while they are still the file's own
    (``"$INVENTORY"``, ``"-F $SSH_CONFIG"``).
    """
    try:
        with open(env_file) as fobj:
            assigned = shell_assignments(fobj.read())
    except OSError:
        return
    seen = {**os.environ, **env_vars}
    for name in _OWN_PATHS:
        value = seen.get(name)
        if (name not in assigned or not value
                or os.path.isabs(os.path.expanduser(value))):
            continue
        env_vars[name] = workspace_file_path(value, workspace_path)
        if name == "INVENTORY" and seen.get("ANSIBLE_INVENTORY") == value:
            env_vars["ANSIBLE_INVENTORY"] = env_vars[name]
        if name == "SSH_CONFIG" and seen.get("ANSIBLE_SSH_ARGS") == f"-F {value}":
            env_vars["ANSIBLE_SSH_ARGS"] = f"-F {shlex.quote(env_vars[name])}"


def source_env_file(env_file_path: str,
                    base: dict[str, str] | None = None) -> dict[str, str]:
    """
    Source a shell environment file and return the exported variables.

    Runs the file inside a bash subshell with ``set -a`` (auto-export),
    then captures the resulting environment.  Only variables that are
    **new or changed** compared to the current process environment are
    returned.

    Args:
        env_file_path: Path to the shell file to source (``~`` is expanded).
        base: Variables the file sees on top of the process environment:
            what was sourced before it.

    Returns:
        A dict of variable names to values that were set or changed by
        the sourced file.

    Raises:
        FileNotFoundError: If the env file does not exist.
        RuntimeError: If sourcing the file fails.
    """
    expanded = os.path.expanduser(env_file_path)
    if not os.path.isfile(expanded):
        raise FileNotFoundError(f"env file not found: {expanded}")

    # Run bash: enable auto-export, source the file, dump env
    cmd = f"set -a && source {shlex.quote(expanded)} && env -0"
    result = subprocess.run(
        ["bash", "-c", cmd],
        capture_output=True,
        text=True,
        env={**os.environ, **(base or {})},
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"failed to source env file {expanded}: {result.stderr.strip()}"
        )

    # Parse null-delimited env output (handles values with newlines)
    sourced_env: dict[str, str] = {}
    for entry in result.stdout.split("\0"):
        if not entry:
            continue
        key, sep, value = entry.partition("=")
        if sep == "=":
            sourced_env[key] = value

    # Return only new/changed variables
    current_env = os.environ
    new_vars: dict[str, str] = {}
    for key, value in sourced_env.items():
        if current_env.get(key) != value:
            new_vars[key] = value

    return new_vars


def load_workspace_env(
    cluster_config: dict,
    workspace_config: dict | None = None,
    ssh_config_fallback: str | None = None,
) -> dict[str, str]:
    """
    Load environment variables for a workspace from the cluster and
    workspace configuration.

    Resolution order:

    1. If ``workspace_config`` has an ``env_file`` key, source that file,
       where boxman writes it (:func:`workspace_file_path`).
    2. If the cluster's ``files`` section contains ``env.sh``, write it to
       the workdir (if not already present) and source it.
    2a. Each of ``INVENTORY``, ``SSH_CONFIG`` and ``ANSIBLE_CONFIG`` the
       env file assigns relative is made absolute under ``workspace.path``,
       where boxman writes what it names (:func:`_resolve_own_paths`). With
       no ``workspace.path`` boxman writes no env file, so the one sourced
       is the user's, and its values are left as written.
    2b. Each file ``workspace.extra_env_files`` lists, in order, where
       :func:`workspace_file_path` puts it: the user's own, which boxman
       never writes or removes. Each sees what was sourced before it and
       wins over it.
    3. Explicit keys in ``workspace_config`` (``gateway_host``, ``ssh_config``,
       ``inventory``, ``salt_master``, ``ansible_config``) override any
       sourced values; a relative path among them is under
       ``workspace.path`` (as written without one).
    4. The same keys declared under the *cluster* (``cluster_config``) are
       layered on top of the workspace ones, so a ``boxman run --cluster
       <name>`` (or ``boxman ssh --cluster``) targets that cluster's own
       inventory / gateway / ssh_config rather than the shared workspace
       defaults. This is what
       makes multi-cluster projects inventory-isolated at the operations
       layer. A relative cluster ``inventory`` / ``ansible_config`` is resolved
       against the cluster's ``workdir`` (tasks usually run from
       ``workspace.path``, so a bare relative path would otherwise miss). A
       relative cluster ``ssh_config`` instead resolves against the workspace
       root, because ``write_ssh_config`` writes a single shared ssh_config
       there (``base = workspace.path or cluster.workdir``) rather than one per
       cluster. A repointed ``INVENTORY`` is mirrored to ``ANSIBLE_INVENTORY``
       (which ansible actually reads), and a repointed ``SSH_CONFIG`` to
       ``ANSIBLE_SSH_ARGS`` (``-F <it>``) while that is still the env file's
       own ``-F $SSH_CONFIG``: one the user set is left as it is.

    Args:
        cluster_config: A single cluster's configuration dict (from conf.yml).
        workspace_config: Optional ``workspace`` section from conf.yml.
        ssh_config_fallback: The ssh_config of a run over the whole project,
            used when nothing above names one (no env file): ``SSH_CONFIG``,
            and ``ANSIBLE_SSH_ARGS``'s ``-F`` unless that is set.

    Returns:
        A merged dict of environment variables ready for task execution.

    Raises:
        ConfigError: The file ``workspace.env_file`` names, or one
            ``workspace.extra_env_files`` lists, is not there, or it, or the
            workspace's ``env.sh``, cannot be sourced.
    """
    env_vars: dict[str, str] = {}
    workspace_config = workspace_config or {}
    workdir = os.path.expanduser(cluster_config.get("workdir", "."))
    # A relative cluster ``ssh_config`` resolves against the workspace root,
    # because ``write_ssh_config`` writes one shared ssh_config there
    # (``base = workspace.path or cluster.workdir``) rather than per cluster.
    ws_path = (
        os.path.expanduser(workspace_config["path"])
        if workspace_config.get("path")
        else None
    )

    # 1. Source explicit env_file from workspace config
    env_file = workspace_config.get("env_file")
    sourced = None
    if env_file:
        env_file = workspace_file_path(env_file, workspace_config.get("path"))
        log.info(f"sourcing workspace env_file: {env_file}")
        try:
            env_vars.update(source_env_file(env_file))
            sourced = env_file
        except FileNotFoundError as exc:
            # boxman writes workspace.files when it provisions the project,
            # its generated env.sh among them, there
            hint = ("; boxman writes it when it provisions the project "
                    "(its first 'boxman up')"
                    if env_file in (workspace_config.get("files") or {})
                    else "")
            raise ConfigError(f"workspace.env_file: {exc}{hint}") from exc
        except RuntimeError as exc:
            raise ConfigError(f"workspace.env_file: {exc}") from exc

    # 2. Fall back to workspace files.env.sh if no explicit env_file
    elif "files" in workspace_config and "env.sh" in workspace_config["files"]:
        ws_path = os.path.expanduser(workspace_config.get("path", workdir))
        env_sh_path = os.path.join(ws_path, "env.sh")
        if os.path.isfile(env_sh_path):
            log.info(f"sourcing workspace env.sh: {env_sh_path}")
            try:
                env_vars.update(source_env_file(env_sh_path))
                sourced = env_sh_path
            except RuntimeError as exc:
                raise ConfigError(f"workspace.files.env.sh: {exc}") from exc
        else:
            log.warning(
                f"workspace defines files.env.sh but {env_sh_path} does not exist "
                f"(run 'boxman provision' first to generate it)"
            )

    # its relative paths, absolute under workspace.path; with none, boxman
    # writes no env file, so the one sourced is the user's, as written
    if sourced and workspace_config.get("path"):
        _resolve_own_paths(sourced, env_vars, workspace_config["path"])

    # boxman's own ANSIBLE_SSH_ARGS, as its env file writes it ("-F
    # $SSH_CONFIG"): the one a conf ssh_config repoints below
    ssh_config = env_vars.get("SSH_CONFIG", os.environ.get("SSH_CONFIG"))
    own_ssh_args = ({f"-F {ssh_config}", f"-F {shlex.quote(ssh_config)}"}
                    if ssh_config else set())

    # 2b. The user's own files, after boxman's env file and before the
    #     explicit keys below
    for path in workspace_config.get("extra_env_files") or []:
        path = workspace_file_path(path, workspace_config.get("path"))
        log.info(f"sourcing workspace extra_env_files: {path}")
        try:
            env_vars.update(source_env_file(path, env_vars))
        except (FileNotFoundError, RuntimeError) as exc:
            raise ConfigError(f"workspace.extra_env_files: {exc}") from exc

    # 3. Explicit overrides. Workspace-level keys apply first; the same keys
    #    declared on the cluster are layered on top (cluster is more specific,
    #    so it wins). This lets each cluster in a multi-cluster project point
    #    at its own inventory / gateway / ssh_config tree.
    #
    #    Path-valued keys are resolved against the *cluster* workdir when they
    #    come from the cluster and are relative — a cluster's `inventory: foo`
    #    lives under its workdir, but tasks usually run from workspace.path, so
    #    leaving it relative would point at the wrong place. Workspace-level
    #    keys are resolved under workspace.path, as workspace_file_path() does
    #    for the files boxman writes (as written without one). Plain values
    #    (gateway/salt host) are never path-resolved.
    value_overrides = {
        "gateway_host": "GATEWAYHOST",
        "salt_master": "SALTMASTER",
    }
    path_overrides = {
        "ssh_config": "SSH_CONFIG",
        "inventory": "INVENTORY",
        "ansible_config": "ANSIBLE_CONFIG",
    }

    def _apply(source: dict, base: str | None, ssh_base: str | None = None) -> None:
        for yaml_key, env_key in value_overrides.items():
            if yaml_key in source:
                env_vars[env_key] = os.path.expanduser(str(source[yaml_key]))
        for yaml_key, env_key in path_overrides.items():
            if yaml_key not in source:
                continue
            val = os.path.expanduser(str(source[yaml_key]))
            # ssh_config is shared at the workspace root (write_ssh_config uses
            # base = workspace.path or cluster.workdir and groups all clusters
            # onto one file), unlike inventory which is written per-cluster. So
            # a relative cluster ssh_config resolves against ssh_base (the
            # workspace root); resolving it against the cluster workdir would
            # point `boxman ssh` / `run` at a file that was never created.
            resolve_base = ssh_base if (env_key == "SSH_CONFIG" and ssh_base) else base
            if resolve_base and not os.path.isabs(val):
                # abspath, not normpath: tasks run with cwd set to the workdir
                # (or workspace.path), so a result that is still relative would
                # be resolved a *second* time against that cwd and miss. With a
                # relative cluster workdir like './.boxman/web' that produced
                # '.boxman/web/.boxman/web/inventory' and ansible fell back to
                # an implicit localhost. Anchoring to the cwd at load time (the
                # project root) makes the value immune to the later chdir; when
                # the workdir is already absolute this is identical to before.
                # This applies to every path override (INVENTORY, SSH_CONFIG,
                # ANSIBLE_CONFIG) — all are consumed by those same chdir'd
                # subprocesses, the workspace-level keys' too (resolved under
                # workspace.path; as written without one).
                val = os.path.abspath(os.path.join(resolve_base, val))
            env_vars[env_key] = val
            # ansible consults ANSIBLE_INVENTORY (which env.sh seeds from
            # INVENTORY); keep it in step so a repointed inventory actually
            # takes effect for `run --cluster`.
            if env_key == "INVENTORY":
                env_vars["ANSIBLE_INVENTORY"] = val
            # ...and ANSIBLE_SSH_ARGS (env.sh's "-F $SSH_CONFIG") follows a
            # repointed ssh_config while it is still boxman's own; a value
            # the user set is theirs
            args = env_vars.get("ANSIBLE_SSH_ARGS",
                                os.environ.get("ANSIBLE_SSH_ARGS"))
            if env_key == "SSH_CONFIG" and args in own_ssh_args:
                env_vars["ANSIBLE_SSH_ARGS"] = f"-F {shlex.quote(val)}"
                own_ssh_args.add(env_vars["ANSIBLE_SSH_ARGS"])

    _apply(workspace_config, os.path.expanduser(workspace_config["path"])
           if workspace_config.get("path") else None)
    _apply(cluster_config, workdir, ssh_base=ws_path or workdir)

    # 4. The whole project's one ssh_config, when nothing above named one
    seen = {**os.environ, **env_vars}
    if ssh_config_fallback and not seen.get("SSH_CONFIG"):
        env_vars["SSH_CONFIG"] = ssh_config_fallback
        if not seen.get("ANSIBLE_SSH_ARGS"):
            env_vars["ANSIBLE_SSH_ARGS"] = f"-F {shlex.quote(ssh_config_fallback)}"

    return env_vars
