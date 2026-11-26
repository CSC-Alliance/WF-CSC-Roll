"""One Windows snapshot session in an application-owned temporary directory."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat

from .snapshot import SnapshotPoller


_CACHE_NAME = 'WF-CSC-Roll-LogSnapshot-v1'
_LEASE_NAME = 'session.lock'
_SLOT_NAMES = ('snapshot.log', 'snapshot.pending')


def local_path(path):
    """Accept absolute paths on local Windows drive letters only."""
    path = Path(path)
    if os.name == 'nt':
        from ctypes import windll

        text = str(path)
        # Accept drive-letter extended paths, not UNC, device namespaces or ADS.
        if text.startswith('\\\\?\\'):
            path = Path(text[4:])
        drive = path.drive
        if (not path.is_absolute() or len(drive) != 2 or drive[1] != ':'
                or not drive[0].isascii() or not drive[0].isalpha() or ':' in str(path)[2:]
                or windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)):
            raise ValueError('Expected an absolute path on a local drive')
    elif not path.is_absolute():
        raise ValueError('Expected an absolute local path')
    return Path(os.path.abspath(path))


def local_stat(path):
    """Check each component without traversing directory or file reparse points."""
    path = local_path(path)
    current = Path(path.anchor)
    info = current.lstat()
    for component in path.parts[1:]:
        if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not stat.S_ISDIR(info.st_mode)):
            raise ValueError('Expected an ordinary local directory')
        current /= component
        info = current.lstat()
    if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('Expected an ordinary local file or directory')
    return info


def _check(path, valid_mode, *, optional=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise
    if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not valid_mode(info.st_mode)
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise ValueError(f'Unexpected snapshot entry type: {path.name}')
    return True


def _clear_slots(directory):
    slots = [directory / name for name in _SLOT_NAMES]
    present = [p for p in slots if _check(p, stat.S_ISREG, optional=True)]
    for path in present:
        path.unlink()


@contextmanager
def temp_log_session(source, assess, *, cancelled=None, raise_errors=False, classify=None):
    """Yield a poller for an explicit source; enter only after user opt-in.

    Call poll synchronously inside the context; do not retain the poller after
    exit. One-shot consumers may reuse the pending slot after poll completes
    if they will not poll again. The persistent empty lease file carries no log
    data; its OS lock is released on process death, so a later session can
    reclaim the two slots.
    """
    if os.name != 'nt':
        raise ValueError('The TEMP snapshot session is Windows-only')
    import msvcrt

    value = os.environ.get('TEMP')
    if not value or not Path(value).is_absolute():
        raise ValueError('TEMP must name an absolute Windows directory')
    root = local_path(Path(value))
    if not stat.S_ISDIR(local_stat(root).st_mode):
        raise ValueError('TEMP must be an ordinary local directory')
    directory = root / _CACHE_NAME
    source = local_path(Path(source).absolute())
    if not stat.S_ISREG(local_stat(source).st_mode):
        raise ValueError('Source is not a regular file')
    directory.mkdir(exist_ok=True)
    _check(directory, stat.S_ISDIR)
    if (source.is_relative_to(directory)
            or os.path.samestat(local_stat(source.parent), directory.lstat())):
        raise ValueError('Source must be outside the application snapshot directory')
    lease = directory / _LEASE_NAME
    _check(lease, stat.S_ISREG, optional=True)
    with lease.open('a+b') as stream:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        # An open descriptor holds the lease through all cleanup and parsing.
        # Leave the lease file in place so competing sessions share one lock.
        _clear_slots(directory)
        try:
            yield SnapshotPoller(source, directory, assess, cancelled=cancelled,
                                 raise_errors=raise_errors, source_stat=local_stat, classify=classify)
        finally:
            _clear_slots(directory)
