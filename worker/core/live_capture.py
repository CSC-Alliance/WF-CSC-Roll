"""Capture bounded, verified windows of an explicitly selected append-only log.

Use after the worker's standard-token gate. Nothing is written or locked on
source; staging is in memory and no source handle escapes to the parser.
"""
from dataclasses import dataclass
from math import isfinite
import os
from pathlib import Path
import stat
from threading import Lock
from time import monotonic

from .snapshot import (ScanCancelled, _SourceChanged, _open_source, _same_or_larger,
                       _source_status, check_cancelled, fingerprint)
from .temp_snapshot import local_path, local_stat


MIN_POLL_INTERVAL = 0.5
MAX_POLL_SECONDS = 2.5
MAX_WINDOW_BYTES = 2 * 1024**2
MAX_RESET_WINDOW_BYTES = 8 * 1024**2
_SENTINEL_BYTES = 4 * 1024
_BLOCK_BYTES = 256 * 1024


@dataclass(frozen=True)
class CaptureResult:
    """Only 'ok' exposes a consumable [start, end) window; prefix is its BOM probe.

    Compare a verified result's opaque generation by identity within this capture.
    It is not a storage/UI key. An explicit rewind resets parsing, not generation.
    """

    status: str
    reset: bool = False
    start: int = 0
    data: bytes = b''
    source_category: str | None = None
    end: int = 0
    observed_end: int = 0
    prefix: bytes = b''
    generation: object | None = None


@dataclass(frozen=True)
class _Checkpoint:
    generation: object
    identity: tuple[int, int]
    offset: int
    observed_end: int
    head: bytes
    tail: bytes
    edge: bytes


class _ReadFailure(Exception):
    """Remember that an access failure occurred on an already-open source read."""


def _key(info):
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Source is not an ordinary local file')
    key = fingerprint(info)
    if not key[1]:
        raise _SourceChanged('Source file identity is unavailable')
    return key


def _blocks(source, start, length, guard):
    if not length:
        return
    guard()
    try:
        source.seek(start)
        while length:
            guard()
            block = source.read(min(length, _BLOCK_BYTES))
            if not block:
                raise _SourceChanged('Source truncated inside the observed window')
            length -= len(block)
            yield block
    except OSError as error:
        raise _ReadFailure(_source_status(error, reading=True)) from error


class LiveCapture:
    """Poll one source, then commit only after the caller accepts the parser result.

    The first nonempty observation of a generation may stage an 8 MiB suffix
    for reset detection. BOF replay and steady-state reads retain the 2 MiB cap.
    The readable end is frozen per poll. The sampled head, bytes preceding the
    accepted/pending offsets and their observed EOF detect many rewrites and
    fast truncate/regrow races without rescanning unsampled history. This is
    not an atomic filesystem snapshot. The deadline is checked between
    synchronous local I/O calls.
    """

    def __init__(self, source, *, classify=None, cancelled=None, clock=monotonic,
                 poll_interval=MIN_POLL_INTERVAL):
        if not isfinite(poll_interval) or poll_interval < MIN_POLL_INTERVAL:
            raise ValueError('Poll interval must be at least 0.5 seconds')
        self._source = Path(source)
        self._classify, self._cancelled = classify, cancelled
        self._clock, self._interval = clock, poll_interval
        self._next = float('-inf')
        self._lock = Lock()
        self._previous = self._observed = self._pending = None
        self._from_start = None

    def reset(self, *, from_start=False):
        """Discard the prior session and any pending result, retaining the rate limit."""
        with self._lock:
            self._previous = self._observed = self._pending = None
            self._from_start = True if from_start else None

    def commit(self, result):
        """Consume exactly the last pending 'ok' result after successful parsing."""
        with self._lock:
            if self._pending is None or self._pending is not result:
                raise ValueError('Capture result is not pending for this session')
            self._previous = self._observed
            self._pending = None
            self._from_start = None

    def poll(self, *, from_start=False):
        """Return a verified window, or a status without advancing the offset.

        from_start requests a bounded BOF window for the last verified generation;
        the request survives throttling/failure but does not cross generations.
        """
        if not self._lock.acquire(blocking=False):
            return CaptureResult('busy')
        try:
            if from_start:
                self._from_start = self._observed.generation if self._observed is not None else True
                self._pending = None
            now = self._clock()
            if now < self._next:
                return CaptureResult('throttled')
            self._next = now + self._interval
            self._pending = None

            def guard():
                check_cancelled(self._cancelled)
                if self._clock() >= now + MAX_POLL_SECONDS:
                    raise _SourceChanged('Capture exceeded its read budget')

            guard()
            path = local_path(self._source)
            before = _key(local_stat(path))
            guard()
            with _open_source(path) as source:
                guard()
                opened = os.fstat(source.fileno())
                opening = _key(opened)
                if not _same_or_larger(before, opening):
                    raise _SourceChanged('Source changed before capture')
                result, checkpoint = self._window(path, source, opening, opened, guard)
            guard()
            # Keep verified continuity evidence even if the parser needs a BOF replay.
            # Only commit() advances the consumer's offset.
            self._observed = checkpoint
            if self._from_start is True:
                self._from_start = checkpoint.generation
            if result.status == 'ok':
                self._pending = result
            return result
        except ScanCancelled:
            return CaptureResult('cancelled')
        except _ReadFailure as error:
            return CaptureResult(error.args[0])
        except (OSError, ValueError) as error:
            return CaptureResult(_source_status(error))
        finally:
            self._lock.release()

    def _window(self, path, source, opening, opened, guard):
        observed_end = opening[2]
        samples = {}

        def sample(start, length):
            key = start, length
            if key not in samples:
                samples[key] = b''.join(_blocks(source, start, length, guard))
            return samples[key]

        def sample_tail(end):
            length = min(_SENTINEL_BYTES, end)
            return sample(end - length, length)

        def check_source(previous):
            guard()
            current = _key(os.fstat(source.fileno()))
            guard()
            named = _key(local_stat(path))
            if not (_same_or_larger(previous, current) and _same_or_larger(current, named)):
                raise _SourceChanged('Source identity or frozen length changed')
            return named

        category = self._classify(opened) if self._classify is not None else None
        head = sample(0, min(_SENTINEL_BYTES, observed_end))
        previous, observed = self._previous, self._observed

        def matches(evidence):
            # mtime alone at the same size is not a cross-poll reset signal: a
            # Windows writer can publish its final timestamp on handle close.
            return (evidence.identity == opening[:2] and evidence.observed_end <= observed_end
                    and head[:len(evidence.head)] == evidence.head
                    and sample_tail(evidence.offset) == evidence.tail
                    and sample_tail(evidence.observed_end) == evidence.edge)

        same_generation = (observed is not None and matches(observed)
                           and (previous is None or previous is observed
                                or previous.generation is not observed.generation or matches(previous)))
        generation = observed.generation if same_generation else object()
        rewind = self._from_start is True or self._from_start is generation
        continuous = not rewind and previous is not None and previous.generation is generation
        budget = MAX_WINDOW_BYTES
        if continuous:
            start = previous.offset
        elif not rewind and (not same_generation or not observed.observed_end) and observed_end > budget:
            budget = MAX_RESET_WINDOW_BYTES
            # Do not let a wider window masquerade as BOF: a complete hard
            # reset must be found before the scanner accepts this range.
            start = max(1, observed_end - budget)
        else:
            start = 0
        end = min(observed_end, start + budget)
        tail, edge = sample_tail(end), sample_tail(observed_end)
        data = b''.join(_blocks(source, start, end - start, guard))
        middle = check_source(opening)

        # Re-read the bounded data and at most seven small samples, never the
        # historical prefix. Check overlaps: the evidence and delivered bytes
        # must refer to the same observation.
        frozen = memoryview(data)
        for (position, length), expected in samples.items():
            low, high = max(start, position), min(end, position + length)
            if low < high and expected[low - position:high - position] != frozen[low - start:high - start]:
                raise _SourceChanged('Sample disagrees with the captured bytes')
            if expected != b''.join(_blocks(source, position, length, guard)):
                raise _SourceChanged('Source continuity sample changed during capture')
        offset = 0
        for block in _blocks(source, start, len(data), guard):
            if block != frozen[offset:offset + len(block)]:
                raise _SourceChanged('Source bytes changed during verification')
            offset += len(block)
        check_source(middle)
        result = CaptureResult('ok' if data else 'unchanged', reset=bool(data) and not continuous,
                               start=start, data=data, source_category=category, end=end,
                               observed_end=observed_end, prefix=head[:2], generation=generation)
        return result, _Checkpoint(generation, opening[:2], end, observed_end, head, tail, edge)
