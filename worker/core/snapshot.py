"""Single-step polling of an explicitly selected local file into an owned cache."""
from contextlib import contextmanager
import errno
from hashlib import sha256
from io import RawIOBase
import os
from pathlib import Path
import stat
from shutil import disk_usage
from threading import Lock
from time import monotonic


# Leave headroom on the TEMP volume. Actual write errors still handle races and quotas.
TEMP_RESERVE_BYTES = 64 * 1024**2


def fingerprint(info):
    # Windows exFAT can report different ctime values through stat and fstat.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class ScanCancelled(Exception):
    pass


def check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise ScanCancelled


def is_disk_full(error):
    return (getattr(error, 'errno', None) == errno.ENOSPC
            or getattr(error, 'winerror', None) in (39, 112))


@contextmanager
def _open_source(path):
    if os.name != 'nt':
        with path.open('rb', buffering=0) as source:
            yield source
        return

    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    # Do not request write or delete access. Share both so existing writers
    # and ordinary file rotation continue while a snapshot is being copied.
    generic_read = 0x80000000
    share_read, share_write, share_delete = 1, 2, 4
    open_existing, normal_attributes = 3, 0x80
    handle = create_file(str(path), generic_read, share_read | share_write | share_delete,
                         None, open_existing, normal_attributes, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        raise OSError(0, ctypes.FormatError(error).strip(), path, error)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        close_handle(handle)
        raise
    try:
        with os.fdopen(fd, 'rb', buffering=0, closefd=False) as source:
            yield source
    finally:
        os.close(fd)


class SnapshotReader(RawIOBase):
    """Read exactly the observed length and hash the bytes seen by the parser."""

    def __init__(self, source, size, previous, cancelled):
        super().__init__()
        self.source, self.remaining, self.cancelled = source, size, cancelled
        self.digest = sha256()
        self.prefix_left = previous[0][2] if previous else 0
        self.prefix = self.digest.digest() if self.prefix_left == 0 else None

    def readable(self):
        return True

    def readinto(self, buffer):
        check_cancelled(self.cancelled)
        if not self.remaining or not buffer:
            return 0
        data = memoryview(buffer)[:self.remaining]
        count = self.source.readinto(data)
        if not count:
            raise OSError('Source truncated')
        if self.prefix_left and self.prefix_left <= count:
            length = self.prefix_left
            self.digest.update(data[:length])
            self.prefix = self.digest.digest()
            self.prefix_left = 0
            self.digest.update(data[length:count])
        else:
            self.digest.update(data[:count])
            self.prefix_left = max(0, self.prefix_left - count)
        self.remaining -= count
        return count

    def continuous(self, key, previous):
        return (previous is not None and key[:2] == previous[0][:2]
                and self.prefix_left == 0 and self.prefix == previous[1])


class SnapshotPoller:
    def __init__(self, source, cache, assess, *, clock=monotonic, cancelled=None, raise_errors=False,
                 source_stat=None, classify=None, reuse_prefix=False):
        self.source = Path(source).absolute()
        self.cache = Path(cache).resolve(strict=True)
        self.snapshot = self.cache / 'snapshot.log'
        self.pending = self.cache / 'snapshot.pending'
        if self.source in (self.snapshot, self.pending):
            raise ValueError('Source must be outside the snapshot slots')
        self.assess, self.clock = assess, clock
        self.cancelled, self.raise_errors = cancelled, raise_errors
        self.source_stat = source_stat or Path.stat
        self.classify, self.reuse_prefix = classify, reuse_prefix
        self._snapshot_key = None
        self._lock, self._next, self._previous = Lock(), float('-inf'), None

    def _require_temp_space(self, extra_bytes):
        if extra_bytes and disk_usage(self.cache).free < extra_bytes + TEMP_RESERVE_BYTES:
            raise OSError(errno.ENOSPC, 'Insufficient space for the complete TEMP snapshot')

    def _slot_key(self):
        try:
            info = self.snapshot.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        return fingerprint(info)

    def _append_and_assess(self, cancelled):
        # Only used with the TEMP session lease held. The staging slot already
        # contains the checked suffix. A failed assessment restores the old slot.
        if self._slot_key() != self._snapshot_key:
            raise OSError('Snapshot changed before append')
        with self.snapshot.open('r+b') as target, self.pending.open('rb') as suffix:
            if fingerprint(os.fstat(target.fileno())) != self._snapshot_key:
                raise OSError('Snapshot changed before append')
            start = target.seek(0, os.SEEK_END)
            try:
                while data := suffix.read(1024**2):
                    check_cancelled(cancelled)
                    target.write(data)
                target.flush()
                result = self.assess(self.snapshot)
                check_cancelled(cancelled)
                return result
            except BaseException:
                target.truncate(start)
                target.flush()
                raise

    @property
    def verified_sha256(self):
        """SHA-256 of the last accepted snapshot bytes, not a reread of the source."""
        return self._previous[1].hex() if self._previous is not None else None

    def poll(self):
        if not self._lock.acquire(blocking=False):
            return {'status': 'busy'}
        owned = False
        try:
            now = self.clock()
            if now < self._next:
                return {'status': 'throttled'}
            self._next = now + 1
            check_cancelled(self.cancelled)
            info = self.source_stat(self.source)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Source is not a regular file')
            key = fingerprint(info)
            previous = self._previous
            reuse = bool(self.reuse_prefix and previous and self._snapshot_key
                         and key[:2] == previous[0][:2] and key[2] >= previous[0][2]
                         and self._slot_key() == self._snapshot_key)
            block = memoryview(bytearray(4 * 1024**2))
            with _open_source(self.source) as source:
                opened = os.fstat(source.fileno())
                if not stat.S_ISREG(opened.st_mode) or fingerprint(opened) != key:
                    raise OSError('Source changed before copy')
                category = self.classify(opened) if self.classify else None
                reader = SnapshotReader(source, info.st_size, previous, self.cancelled)
                if reuse:
                    # Hash actual source bytes, including when timestamps are identical.
                    while reader.prefix_left:
                        reader.readinto(block[:reader.prefix_left])
                    if not reader.continuous(key, previous):
                        reuse = False
                        source.seek(0)
                        reader = SnapshotReader(source, info.st_size, previous, self.cancelled)
                if not reuse or reader.remaining:
                    # A suffix occupies the staging slot and the final slot briefly.
                    self._require_temp_space(reader.remaining * (2 if reuse else 1))
                    with self.pending.open('xb') as output:
                        owned = True
                        while count := reader.readinto(block):
                            output.write(block[:count])
                if fingerprint(os.fstat(source.fileno())) != key or fingerprint(self.source_stat(self.source)) != key:
                    raise OSError('Source changed during copy')
                content = reader.digest.digest()
                continuous = reader.continuous(key, previous)
            check_cancelled(self.cancelled)
            if continuous and key[2] == previous[0][2] and (reuse or not self.reuse_prefix):
                self._previous = (key, content)
                return {'status': 'unchanged'}
            if reuse:
                result = self._append_and_assess(self.cancelled)
            else:
                result = self.assess(self.pending)
                check_cancelled(self.cancelled)
                os.replace(self.pending, self.snapshot)
                owned = False
            if self.reuse_prefix:
                self._snapshot_key = self._slot_key()
            self._previous = (key, content)
            reset = not continuous
            update = {'status': 'updated', 'result': result}
            if category is not None:
                update['source_category'] = category
            if reset:
                update['reset_baseline'] = True
            return update
        except ScanCancelled:
            return {'status': 'cancelled'}
        except (OSError, ValueError) as error:
            self._previous = None
            if self.raise_errors:
                raise
            return {'status': 'disk_full' if is_disk_full(error) else 'snapshot_error'}
        finally:
            try:
                if owned:
                    self.pending.unlink(missing_ok=True)
            finally:
                self._lock.release()
