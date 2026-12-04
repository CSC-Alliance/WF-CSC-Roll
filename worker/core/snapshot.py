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


class _SourceChanged(OSError):
    pass


def _same_or_larger(before, after):
    """Accept changes in mtime only together with an increase in length."""
    return before[:2] == after[:2] and (before[2:] == after[2:] or after[2] > before[2])


def _source_status(error, *, reading=False):
    winerror = getattr(error, 'winerror', None)
    # The Windows CRT maps an exclusive byte-range lock to EACCES without
    # retaining its WinError. Only interpret this form as busy on an open read.
    locked_read = (reading and os.name == 'nt' and winerror is None
                   and getattr(error, 'errno', None) == errno.EACCES)
    if isinstance(error, _SourceChanged) or winerror in (32, 33) or locked_read:
        return 'source_busy'
    if isinstance(error, FileNotFoundError) or winerror in (2, 3):
        return 'source_missing'
    if isinstance(error, PermissionError) or winerror == 5:
        return 'source_denied'
    return 'snapshot_error'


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
            raise _SourceChanged('Source truncated')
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
    """Poll into owned TEMP slots; report an update only after its installation.

    assess_verified(path, previous_size, reset_baseline) is an alternative to
    assess(path). It reads a verified TEMP candidate synchronously and must
    close it before returning. On reset, previous_size is zero; otherwise it is
    the last accepted byte length. Commit parser state only on an updated outcome.
    The interval limits poll start times, not how long full source validation takes.
    """

    def __init__(self, source, cache, assess=None, *, clock=monotonic, cancelled=None, raise_errors=False,
                 source_stat=None, classify=None, reuse_prefix=False, assess_verified=None, poll_interval=1.0):
        if (assess is None) == (assess_verified is None):
            raise ValueError('Provide exactly one snapshot assessment callback')
        if not 0 < poll_interval < float('inf'):
            raise ValueError('Poll interval must be finite and positive')
        self.source = Path(source).absolute()
        self.cache = Path(cache).resolve(strict=True)
        self.snapshot = self.cache / 'snapshot.log'
        self.pending = self.cache / 'snapshot.pending'
        if self.source in (self.snapshot, self.pending):
            raise ValueError('Source must be outside the snapshot slots')
        self.assess, self.assess_verified = assess, assess_verified
        self.clock, self.poll_interval = clock, poll_interval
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

    def _assess(self, candidate, previous_size, reset):
        if self.assess_verified is not None:
            return self.assess_verified(candidate, previous_size, reset)
        return self.assess(candidate)

    def _append_and_assess(self, cancelled, previous_size):
        # Only used with the TEMP session lease held. The staging slot already
        # contains the checked suffix. A failed assessment restores the old slot.
        if self._slot_key() != self._snapshot_key:
            raise OSError('Snapshot changed before append')
        restored = False
        try:
            with self.snapshot.open('r+b') as target, self.pending.open('rb') as suffix:
                if fingerprint(os.fstat(target.fileno())) != self._snapshot_key:
                    raise OSError('Snapshot changed before append')
                start = target.seek(0, os.SEEK_END)
                try:
                    while data := suffix.read(1024**2):
                        check_cancelled(cancelled)
                        target.write(data)
                    target.flush()
                    result = self._assess(self.snapshot, previous_size, False)
                    check_cancelled(cancelled)
                    return result
                except BaseException:
                    target.truncate(start)
                    target.flush()
                    restored = True
                    raise
        except BaseException:
            if self.assess_verified is not None:
                # Rolling back normally changes mtime, not the accepted bytes.
                self._snapshot_key = None
                if restored:
                    try:
                        self._snapshot_key = self._slot_key()
                    except OSError:
                        pass  # The prior parser state survives; rebuild the slot next time.
            raise

    def _source_key(self, info):
        if not stat.S_ISREG(info.st_mode):
            raise _SourceChanged('Source changed during copy')
        return fingerprint(info)

    def _source_keys(self, source):
        return (self._source_key(os.fstat(source.fileno())),
                self._source_key(self.source_stat(self.source)))

    @property
    def verified_sha256(self):
        """SHA-256 of the last accepted snapshot bytes, not a reread of the source."""
        return self._previous[1].hex() if self._previous is not None else None

    def poll(self):
        if not self._lock.acquire(blocking=False):
            return {'status': 'busy'}
        owned = False
        source_stage = None
        try:
            now = self.clock()
            if now < self._next:
                return {'status': 'throttled'}
            self._next = now + self.poll_interval
            check_cancelled(self.cancelled)
            source_stage = 'source'
            info = self.source_stat(self.source)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Source is not a regular file')
            key = fingerprint(info)
            source_stage = None
            previous = self._previous
            reuse = bool(self.reuse_prefix and previous and self._snapshot_key
                         and key[:2] == previous[0][:2] and key[2] >= previous[0][2]
                         and self._slot_key() == self._snapshot_key)
            block = memoryview(bytearray(4 * 1024**2))
            source_stage = 'source'
            with _open_source(self.source) as source:
                opened = os.fstat(source.fileno())
                if not stat.S_ISREG(opened.st_mode) or fingerprint(opened) != key:
                    raise _SourceChanged('Source changed before copy')
                source_stage = None
                category = self.classify(opened) if self.classify else None
                source_stage = 'read'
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
                    source_stage = None
                    self._require_temp_space(reader.remaining * (2 if reuse else 1))
                    with self.pending.open('xb') as output:
                        owned = True
                        while True:
                            source_stage = 'read'
                            count = reader.readinto(block)
                            source_stage = None
                            if not count:
                                break
                            output.write(block[:count])
                source_stage = 'source'
                after_handle, after_path = self._source_keys(source)
                content = reader.digest.digest()
                if after_handle != key or after_path != key:
                    if not (self.assess_verified is not None and key[1]
                            and after_handle[2] > key[2] and after_path[2] > key[2]
                            and _same_or_larger(key, after_handle)
                            and _same_or_larger(after_handle, after_path)):
                        raise _SourceChanged('Source changed during copy')
                    # Both lookups observed growth of the same file. Only use
                    # the original length, and compare *all* its bytes again
                    # on the original handle before accepting that prefix.
                    source_stage = 'read'
                    source.seek(0)
                    verification = SnapshotReader(source, key[2], None, self.cancelled)
                    while verification.readinto(block):
                        pass
                    if verification.digest.digest() != content:
                        raise _SourceChanged('Source prefix changed during copy')
                    source_stage = 'source'
                    verified_handle, verified_path = self._source_keys(source)
                    if not (_same_or_larger(after_path, verified_handle)
                            and _same_or_larger(verified_handle, verified_path)):
                        raise _SourceChanged('Source changed during prefix verification')
                continuous = reader.continuous(key, previous)
            source_stage = None
            check_cancelled(self.cancelled)
            if continuous and key[2] == previous[0][2] and (reuse or not self.reuse_prefix):
                self._previous = (key, content)
                return {'status': 'unchanged'}
            reset = not continuous or (self.assess_verified is not None and self.reuse_prefix and not reuse)
            previous_size = 0 if reset else previous[0][2]
            if reuse:
                result = self._append_and_assess(self.cancelled, previous_size)
            else:
                result = self._assess(self.pending, previous_size, reset)
                check_cancelled(self.cancelled)
                os.replace(self.pending, self.snapshot)
                owned = False
            if self.reuse_prefix:
                self._snapshot_key = self._slot_key()
            self._previous = (key, content)
            update = {'status': 'updated', 'result': result}
            if category is not None:
                update['source_category'] = category
            if reset:
                update['reset_baseline'] = True
            return update
        except ScanCancelled:
            return {'status': 'cancelled'}
        except (OSError, ValueError) as error:
            if self.assess_verified is None:
                self._previous = None  # Preserve legacy failure/recovery semantics.
            if self.raise_errors:
                raise
            if self.assess_verified is not None and source_stage:
                return {'status': _source_status(error, reading=source_stage == 'read')}
            return {'status': 'disk_full' if is_disk_full(error) else 'snapshot_error'}
        finally:
            try:
                if owned:
                    self.pending.unlink(missing_ok=True)
            finally:
                self._lock.release()
