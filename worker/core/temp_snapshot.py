"""One Windows snapshot session in an application-owned temporary directory."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
from time import time

from .snapshot import SnapshotPoller


_CACHE_NAME = 'WCR-Kappa-LogSnapshot-v1'
_LEASE_NAME = 'session.lock'
_SLOT_NAMES = ('snapshot.log', 'snapshot.pending')


def standard_worker_process():
    """Check the primary Windows process token before accepting a filesystem job."""
    if os.name != 'nt':
        return True  # Offline tests also run on non-Windows hosts.
    try:
        from ctypes import POINTER, WinDLL, byref, sizeof, wintypes

        kernel = WinDLL('kernel32.dll', winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        token_api = WinDLL('advapi32.dll', winmode=0x800)
        current = kernel.GetCurrentProcess
        current.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        open_token = token_api.OpenProcessToken
        open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD, POINTER(wintypes.HANDLE))
        open_token.restype = wintypes.BOOL
        token_info = token_api.GetTokenInformation
        token_info.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, POINTER(wintypes.DWORD))
        token_info.restype = wintypes.BOOL
        token = wintypes.HANDLE()
        if not open_token(current(), 0x0008, byref(token)):  # TOKEN_QUERY
            return False
        try:
            elevated, length = wintypes.DWORD(), wintypes.DWORD()
            return bool(token_info(token, 20, byref(elevated), sizeof(elevated), byref(length))  # TokenElevation
                        and length.value == sizeof(elevated) and elevated.value == 0)
        finally:
            close(token)
    except (OSError, ImportError, AttributeError):
        return False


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


def _existing_slots(directory):
    slots = (directory / name for name in _SLOT_NAMES)
    return [path for path in slots if _check(path, stat.S_ISREG, optional=True)]


def _clear_slots(directory):
    for path in _existing_slots(directory):
        path.unlink()


def _cache_root(portable_root, *, create=False):
    if portable_root is None:
        value = os.environ.get('TEMP')
        if not value or not Path(value).is_absolute():
            raise ValueError('TEMP must name an absolute Windows directory')
        return local_path(Path(value))
    base = local_path(portable_root)
    for name in ('data', 'cache'):
        if not stat.S_ISDIR(local_stat(base).st_mode):
            raise ValueError('Portable storage parent is not an ordinary local directory')
        base /= name
        if create:
            base.mkdir(exist_ok=True)
        if not stat.S_ISDIR(local_stat(base).st_mode):
            raise ValueError('Portable storage is not an ordinary local directory')
    return base


def purge_expired_snapshots(*, now=None, max_age=24 * 60 * 60, portable_root=None):
    """Remove only inactive application slots older than max_age; preserve the lease."""
    if os.name != 'nt' or max_age <= 0:
        return 0
    import msvcrt

    try:
        directory = _cache_root(portable_root) / _CACHE_NAME
        if not stat.S_ISDIR(local_stat(directory).st_mode):
            return 0
        lease = directory / _LEASE_NAME
        if not _check(lease, stat.S_ISREG, optional=True):
            return 0
        with lease.open('r+b') as stream:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            if os.fstat(stream.fileno()).st_size or not os.path.samestat(os.fstat(stream.fileno()), lease.lstat()):
                return 0
            cutoff = (time() if now is None else now) - max_age
            slots = _existing_slots(directory)
            removed = 0
            for path in slots:
                if _check(path, stat.S_ISREG, optional=True) and path.lstat().st_mtime <= cutoff:
                    path.unlink()
                    removed += 1
            return removed
    except (OSError, ValueError):
        return 0  # Busy, missing, or changed paths are left to a subsequent check.


@contextmanager
def temp_log_session(source, assess=None, *, cancelled=None, raise_errors=False, classify=None,
                     reuse_prefix=False, assess_verified=None, poll_interval=1.0, portable_root=None):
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

    root = _cache_root(portable_root, create=True)
    if not stat.S_ISDIR(local_stat(root).st_mode):
        raise ValueError('TEMP must be an ordinary local directory')
    directory = root / _CACHE_NAME
    source = local_path(Path(source).absolute())
    if assess_verified is None and not stat.S_ISREG(local_stat(source).st_mode):
        raise ValueError('Source is not a regular file')
    directory.mkdir(exist_ok=True)
    _check(directory, stat.S_ISDIR)
    if source.is_relative_to(directory):
        raise ValueError('Source must be outside the application snapshot directory')
    try:
        source_parent = local_stat(source.parent)
    except (FileNotFoundError, PermissionError):
        if assess_verified is None:
            raise
        # Each poll still validates every source component before opening it.
    else:
        if os.path.samestat(source_parent, directory.lstat()):
            raise ValueError('Source must be outside the application snapshot directory')
    lease = directory / _LEASE_NAME
    if not _check(lease, stat.S_ISREG, optional=True) and _existing_slots(directory):
        # A cooperating first session creates its lease before either slot.
        # Recheck for that case; otherwise leave pre-existing files alone.
        if not _check(lease, stat.S_ISREG, optional=True):
            raise ValueError('Snapshot slots exist without an application lease')
    with lease.open('a+b') as stream:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        if os.fstat(stream.fileno()).st_size != 0:
            raise ValueError('Expected an empty snapshot lease')
        # An open descriptor holds the lease through all cleanup and parsing.
        # Leave the lease file in place so competing sessions share one lock.
        _clear_slots(directory)
        try:
            yield SnapshotPoller(source, directory, assess, cancelled=cancelled,
                                 raise_errors=raise_errors, source_stat=local_stat, classify=classify,
                                 reuse_prefix=reuse_prefix, assess_verified=assess_verified, poll_interval=poll_interval)
        finally:
            _clear_slots(directory)
