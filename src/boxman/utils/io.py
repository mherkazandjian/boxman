import errno
import os
import secrets
import tempfile

from boxman import log


def mkstemp_in(directory: str, prefix: str = '',
               suffix: str = '') -> tuple[int, str]:
    """
    ``tempfile.mkstemp(dir=directory)``, but the file is created in
    *directory* as given.

    Since Python 3.12 mkstemp makes *directory* absolute before it creates
    the file, and that folds ``link/..`` as text into what can be another
    directory than the one the kernel resolves it to (#260). A file staged
    there is not the one written by its name in *directory*, nor beside the
    target it is renamed over.

    :param directory: where to create the file
    :param prefix: the start of its name
    :param suffix: the end of its name
    :return: a descriptor open on it for reading and writing, and its
        absolute name: *directory* joined onto the working directory when
        relative, with nothing folded
    :raises OSError: if it cannot be created
    """
    if not os.path.isabs(directory):
        directory = os.path.join(os.getcwd(), directory)
    # what mkstemp does: a new file of our own, never one through a symlink
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for _ in range(tempfile.TMP_MAX):
        path = os.path.join(directory,
                            f'{prefix}{secrets.token_hex(4)}{suffix}')
        try:
            return os.open(path, flags, 0o600), path
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, 'no unused temporary name', directory)


def unwritable(path: str) -> str | None:
    """
    Why :func:`write_files` could not write *path*, its folders made as
    needed, or None: *path* is a folder, or a file that cannot be written;
    or the nearest folder on its way that is there is not a folder, or
    cannot be written into. Asked ahead, before anything is made; what it
    cannot foresee (a full disk) is the write's own error.
    """
    if os.path.isdir(path):
        return "Is a directory"
    if os.path.exists(path):
        return None if os.access(path, os.W_OK) else "Permission denied"
    parent = os.path.dirname(os.path.abspath(path))
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    if not os.path.isdir(parent):
        return "Not a directory"
    return (None if os.access(parent, os.W_OK | os.X_OK)
            else "Permission denied")


def write_files(files: dict[str, str], rootdir: str | None = None,
                keep=(), missing_only: bool = False) -> list[str]:
    """
    Write files to the filesystem. The files are specified as a dictionary
    where the keys are the file paths and the values are the file contents.

    :param files: Dictionary mapping file paths to their contents
    :param rootdir: Optional root directory where files will be created
    :param keep: keys of *files* never overwritten (the project's env file
        and ansible config), whatever their names
    :param missing_only: write only the files that are not there, and name
        in a warning each one that cannot be written instead of raising
    :return: the keys of *keep* that were there, so kept
    """
    kept = []
    for _fpath in files:
        if rootdir:
            fpath = os.path.join(rootdir, _fpath)
        else:
            fpath = _fpath

        fpath = os.path.normpath(os.path.expanduser(fpath))

        if missing_only and os.path.exists(fpath):
            continue
        if _fpath in keep and os.path.exists(fpath):
            log.warning(f'{os.path.basename(fpath)} already exists, '
                        f'skipping: {fpath}')
            kept.append(_fpath)
            continue

        log.info(f'provision file {fpath}')

        dirpath = os.path.dirname(fpath)
        try:
            if not os.path.exists(dirpath):
                os.makedirs(dirpath, exist_ok=True)
            with open(fpath, 'w') as fobj:
                fobj.write(files[_fpath])
        except OSError as exc:
            if not missing_only:
                raise
            # up restores what it can of what is missing, and goes on
            log.warning(f'could not write the missing file {fpath}: '
                        f'{exc.strerror or exc}')
    return kept
