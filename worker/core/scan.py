"""Conservative mission-window extraction from a completed local snapshot."""
import codecs
from dataclasses import dataclass
from heapq import merge
from io import TextIOWrapper
import re

from .snapshot import check_cancelled

MAX_LINE = 8192

NODE = r'(?:SolNode\d+|ClanNode\d+|SettlementNode\d+)(?:_EliteAlert)?'
PREFIX = r'^\s*\d+(?:\.\d+)?\s+[^\r\n]{1,100}?\[[A-Za-z]+\]:\s*'
CACHED = re.compile(PREFIX + rf'(?:ThemedSquadOverlay\.lua: )?Cached mission name=.{{1,512}}\(({NODE})\)\s*$')
SYNC = re.compile(PREFIX + rf'.{{0,160}}?SyncAutoPopulatedConsumables for mission (MT_\w+) with location ({NODE})(?:\s|$)')
BOUNDARY = re.compile(PREFIX + r'.{0,160}?(Game successfully connected to:|SS_STARTED to SS_ENDING|TopMenu\.lua: Abort)')
LAYOUT = re.compile(PREFIX + r'/Lotus/Levels/Proc/([A-Za-z0-9]+(?:/[A-Za-z0-9]+)*)/([A-Za-z0-9+_\-]{1,4096})\.lp[ \t]*$')

HOST_LAUNCH = re.compile(PREFIX + rf'ThemedSquadOverlay\.lua: Lobby::Host_StartMatch: launching level for ({NODE}) \([^()\r\n]{{1,128}}\)')
UR = 'ClanNode16'
UR_GENERATOR = 'Grineer/GrineerGalleonDisruption'

SECONDS = r'^\s*(\d{1,12}(?:\.\d{1,9})?)\s+'
CLOCK = re.compile(SECONDS)
MISSION_CONNECT = re.compile(SECONDS + r'Sys \[Info\]:\s*===\[ Game successfully connected to: \S.{0,256}?\s*\]===\s*$')
EXTRACTION = re.compile(SECONDS + r'Script \[Info\]:\s*ExtractionTimer\.lua: EOM: All players extracting\s*$')
MISSION_SUCCESS = re.compile(SECONDS + r'Script \[Info\]:\s*EndOfMatch\.lua: Mission Succeeded\s*$')
PLAYER_ABORT = re.compile(SECONDS + r'Script \[Info\]:\s*TopMenu\.lua: Abort: (?i:host/no session)\s*$')
SESSION_END = re.compile(SECONDS + r'Net \[Info\]:\s*.{0,160}?\bSS_STARTED to SS_ENDING\b')


class ArchiveEvidence:
    def __init__(self, identity):
        self.opened = self.seconds(CLOCK.match(identity))
        self.synced = self.connected = self.extracted = self.succeeded = None
        self.mode_conflict = False

    @staticmethod
    def seconds(match):
        return float(match[1]) if match else None

    def connect(self, line, layouts):
        # The first connection with a unique layout and a just-loaded, matching
        # node continues this mission; every other connection closes it.
        if self.connected is not None or self.synced is None or len(layouts) != 1:
            return False
        stamp = self.seconds(MISSION_CONNECT.fullmatch(line))
        if stamp is None or self.opened is None or not self.opened <= self.synced <= stamp <= self.synced + 5:
            return False
        self.connected = stamp
        return True

    def observe(self, line):
        if 'All players extracting' in line and (event := EXTRACTION.fullmatch(line)):
            self.extracted = self.seconds(event)
            self.succeeded = None
        elif self.extracted is not None and 'Mission Succeeded' in line and (event := MISSION_SUCCESS.fullmatch(line)):
            stamp = self.seconds(event)
            if 0 <= stamp - self.extracted <= 1:
                self.succeeded = stamp

    def close(self, row, boundary):
        row['outcome'] = 'unknown'
        if boundary is None or self.opened is None:
            return row
        terminal = self.seconds(PLAYER_ABORT.fullmatch(boundary))
        if terminal is not None and terminal >= self.opened:
            row['outcome'] = 'aborted'
        elif self.succeeded is not None and self.extracted >= self.opened:
            end = self.seconds(SESSION_END.match(boundary))
            if end is not None and self.succeeded <= end <= self.extracted + 20:
                row['outcome'] = 'settled'
                terminal = self.extracted
        if row['outcome'] != 'unknown' and self.connected is not None and terminal >= self.connected:
            row['elapsed_seconds'] = round(terminal - self.connected, 6)
        return row


def describe_window(node, mode, layouts, marker, ur_host=False):
    if node is None:
        return {'status': 'waiting_for_identity'}
    if len(layouts) != 1:
        return {'status': 'waiting_for_layout' if not layouts else 'ambiguous_layout'}
    generator, code = next(iter(layouts))
    row = dict(status='identified', node=node.removesuffix('_EliteAlert'),
               arbitration=node.endswith('_EliteAlert'), mode=mode, generator=generator, code=code,
               mission_marker=marker)
    if ur_host and generator == UR_GENERATOR:
        row['arbitration_evidence'] = 'host_launch'
    return row


def scan_windows(lines, *, archive, diagnostics=False, strict_mode=False, numbered=False):
    # No identity/seed is inherited from an ended mission. Each Cached marker
    # starts an identity window; do not combine two different layouts in it.
    node = mode = None
    layouts = set()
    marker = evidence = None
    ur_host = False

    def history(boundary=None, *, at_eof=False):
        identity = {'status': 'ambiguous_mode'} if strict_mode and evidence.mode_conflict else describe_window(node, mode, layouts, marker, ur_host)
        row = evidence.close(identity, boundary)
        if diagnostics and row['status'] != 'identified':
            # Internal snapshot evidence for skipped windows; drawable rows are unchanged.
            row.update(node=node.removesuffix('_EliteAlert'), arbitration=node.endswith('_EliteAlert'),
                       mode=mode, open_at_eof=at_eof and evidence.extracted is None)
            if ur_host:
                row['host_launch_seen'] = True
        return row

    for line_number, line in (lines if numbered else enumerate(lines, 1)):
        if not line.endswith('\n') or len(line) > MAX_LINE:
            continue
        line = line.rstrip('\r\n')
        if boundary := BOUNDARY.match(line):
            if archive and node is not None:
                if boundary[1] == 'Game successfully connected to:' and evidence.connect(line, layouts):
                    continue
                yield history(line)
            node = mode = evidence = None
            ur_host = False
            layouts.clear()
        elif cached := CACHED.fullmatch(line):
            if archive and node is not None:
                yield history()
            candidate = cached[1]
            if archive or node != candidate:
                mode = None
            node = candidate
            marker = line_number
            ur_host = False
            evidence = ArchiveEvidence(line) if archive else None
            layouts.clear()
        elif archive and 'launching level for ' in line and (launch := HOST_LAUNCH.fullmatch(line)):
            candidate = launch[1]
            if node is not None and (node.removesuffix('_EliteAlert') != candidate.removesuffix('_EliteAlert')
                                     or layouts or ur_host):
                yield history()
                node = mode = evidence = None
                ur_host = False
                layouts.clear()
            if candidate == UR + '_EliteAlert':
                node = candidate
                mode = None
                marker = line_number
                ur_host = True
                evidence = ArchiveEvidence(line)
        elif sync := SYNC.match(line):
            if node == sync[2] or (ur_host and sync[2] == UR):
                if archive and strict_mode and mode is not None and mode != sync[1]:
                    evidence.mode_conflict = True
                mode = sync[1]
                if archive:
                    evidence.synced = evidence.seconds(CLOCK.match(line))
            elif node is not None:
                if archive:
                    yield history()
                node = mode = evidence = None
                ur_host = False
                layouts.clear()
        elif (layout := LAYOUT.fullmatch(line)) and node is not None:
            if layout[1].rsplit('/', 1)[-1].lower() in {'playership', 'dojo', 'relay'}:
                continue
            # Only need to distinguish a unique seed from ambiguity.
            if len(layouts) < 2:
                layouts.add(layout.groups())
        elif archive and evidence is not None:
            evidence.observe(line)
    if archive and node is not None:
        yield history(at_eof=True)
    elif not archive:
        yield describe_window(node, mode, layouts, marker)


def scan_lines(lines):
    return next(scan_windows(lines, archive=False))


def bounded_lines(stream, cancelled):
    # Emit one item per physical line for stable mission markers. Discard an
    # oversized line through its newline, never parsing its tail as a new line.
    while True:
        check_cancelled(cancelled)
        line = stream.readline(MAX_LINE + 1)
        if not line:
            return
        if len(line) > MAX_LINE:
            while not line.endswith('\n'):
                check_cancelled(cancelled)
                line = stream.readline(MAX_LINE + 1)
                if not line:
                    break
            yield ''
        else:
            yield line


def stream_windows(stream, *, archive, cancelled=None, diagnostics=False, strict_mode=False):
    check_cancelled(cancelled)
    bom = stream.peek(3)
    encoding = 'utf-16' if bom.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else 'utf-8-sig'
    text = TextIOWrapper(stream, encoding=encoding, errors='replace', newline=None)
    try:
        yield from scan_windows(bounded_lines(text, cancelled), archive=archive, diagnostics=diagnostics, strict_mode=strict_mode)
    finally:
        text.detach()



_LIVE_BLOCK = 1024 * 1024
# A valid decoded line (including the normalized LF) has at most MAX_LINE
# characters. Allow room here for four bytes per character and a UTF-8 BOM.
_LIVE_MAX_BYTES = MAX_LINE * 4 + 3
_BOUNDARY_LITERALS = (b'Game successfully connected to:', b'SS_STARTED to SS_ENDING',
                      b'TopMenu.lua: Abort')
_LIVE_LITERALS = (*_BOUNDARY_LITERALS, b'Cached mission name=',
                  b'SyncAutoPopulatedConsumables for mission ', b'/Lotus/Levels/Proc/')


def _positions(block, token, start, stop):
    while (offset := block.find(token, start, stop)) != -1:
        yield offset
        start = offset + len(token)


def _decode_line(line, first=False):
    text = line.decode('utf-8-sig' if first else 'utf-8', errors='replace')
    return text if len(text) < MAX_LINE else None


@dataclass(frozen=True)
class LiveCheckpoint:
    """Opaque live resume state. Only offset is part of the caller contract."""
    offset: int = 0
    encoding: str | None = None
    decoder: tuple = (b'', 2)
    line_number: int = 0
    pending_cr: bool = False
    partial: bytes | None = b''
    mission: tuple = (None, None, (), None)
    # None preserves the legacy stream interface with absolute file line numbers.
    anchor: int | None = None


class _LiveFramer:
    def __init__(self, checkpoint):
        self.line_number = checkpoint.line_number
        self.pending_cr = checkpoint.pending_cr
        self.partial = checkpoint.partial
        self.from_bof = not checkpoint.anchor

    def feed(self, block):
        if not block:
            return
        if self.pending_cr and block.startswith(b'\n'):
            block = block[1:]
        # CR already terminated its line. A subsequent LF just extends CRLF.
        self.pending_cr = block.endswith(b'\r')
        if not block:
            return
        if b'\r' in block:
            block = block.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        last = block.rfind(b'\n')
        if last < 0:
            if self.partial is not None and len(self.partial) + len(block) <= _LIVE_MAX_BYTES:
                self.partial += block
            else:
                self.partial = None  # Skip an oversized physical line, including its suffix.
            return

        cursor = 0
        if self.partial != b'':
            end = block.find(b'\n')
            self.line_number += 1
            if self.partial is not None and len(self.partial) + end <= _LIVE_MAX_BYTES:
                line = self.partial + block[:end]
                if any(token in line for token in _LIVE_LITERALS):
                    text = _decode_line(line, self.from_bof and self.line_number == 1)
                    if text is not None:
                        yield self.line_number, text
            cursor = end + 1
        self.partial = block[last + 1:] if len(block) - last - 1 <= _LIVE_MAX_BYTES else None
        for hit in merge(*(_positions(block, token, cursor, last) for token in _LIVE_LITERALS)):
            if hit < cursor:
                continue
            start = max(cursor, block.rfind(b'\n', cursor, hit) + 1)
            end = block.find(b'\n', hit, last + 1)
            self.line_number += block.count(b'\n', cursor, start) + 1
            if end - start <= _LIVE_MAX_BYTES:
                text = _decode_line(block[start:end], self.from_bof and self.line_number == 1)
                if text is not None:
                    yield self.line_number, text
            cursor = end + 1
        self.line_number += block.count(b'\n', cursor, last + 1)


class _LiveMission:
    def __init__(self, checkpoint):
        self.node, self.mode, layouts, self.marker = checkpoint.mission
        self.layouts = set(layouts)
        self.anchor = checkpoint.anchor

    def state(self):
        return self.node, self.mode, tuple(self.layouts), self.marker

    def row(self):
        row = describe_window(self.node, self.mode, self.layouts, self.marker)
        if self.anchor is not None and 'mission_marker' in row:
            row['anchor'] = self.anchor
        return row

    def observe(self, number, line, on_event):
        closed = None
        fields = {}
        if BOUNDARY.match(line):
            kind, reset = 'boundary', True
        elif cached := CACHED.fullmatch(line):
            kind, reset = 'identity', False
            if on_event is not None and self.node is not None:
                closed = self.row()
            candidate = cached[1]
            if self.node != candidate:
                self.mode = None
            self.node, self.marker = candidate, number
            self.layouts.clear()
        elif sync := SYNC.match(line):
            kind, reset = 'sync', self.node is not None and self.node != sync[2]
            if self.node == sync[2]:
                self.mode = sync[1]
        elif (layout := LAYOUT.fullmatch(line)) and self.node is not None:
            if layout[1].rsplit('/', 1)[-1].lower() in {'playership', 'dojo', 'relay'}:
                return
            kind, reset = 'layout', False
            if len(self.layouts) < 2:
                self.layouts.add(layout.groups())
            fields['layout'] = layout.groups()
        else:
            return
        if reset:
            if on_event is not None and self.node is not None:
                closed = self.row()
            self.node = self.mode = self.marker = None
            self.layouts.clear()
        if on_event is not None:
            if self.anchor is not None:
                fields['anchor'] = self.anchor
            on_event(dict(kind=kind, line_number=number, row=self.row(), closed=closed, **fields))


def _read_exact(stream, length):
    data = stream.read(length)
    if len(data) == length:
        return data
    parts = [data]
    length -= len(data)
    while length:
        if not (data := stream.read(length)):
            raise OSError('Live log ended before the observed size')
        parts.append(data)
        length -= len(data)
    return b''.join(parts)


def _aligned_positions(block, token, start, stop, unit, phase, *, reverse=False):
    find = block.rfind if reverse else block.find
    while (offset := find(token, start, stop)) != -1:
        if offset % unit == phase:
            yield offset
        if reverse:
            stop = offset + len(token) - 1
        else:
            start = offset + 1


def _find_live_reset(block, *, base, encoding, cancelled, start=0, end=None):
    """Find the latest reset whose physical line is entirely inside the observed bytes."""
    unit = 1 if encoding == 'utf-8' else 2
    phase = -base % unit
    cr, lf = ('\r'.encode(encoding), '\n'.encode(encoding))
    tokens = (token if unit == 1 else token.decode('ascii').encode(encoding)
              for token in _BOUNDARY_LITERALS)
    end = len(block) if end is None else end
    hits = merge(*(_aligned_positions(block, token, start, end + len(token) - 1,
                                      unit, phase, reverse=True) for token in tokens), reverse=True)
    previous = len(block)
    for hit in hits:
        if hit >= previous:
            continue
        check_cancelled(cancelled)
        lo = max(0, hit - _LIVE_MAX_BYTES - unit)
        before = max(next(_aligned_positions(block, eol, lo, hit, unit, phase, reverse=True), -1)
                     for eol in (cr, lf))
        if before < 0 and (base or lo):
            previous = lo  # No aligned separator in this part of the suspect line.
            continue  # A suffix never proves the start of its first physical line.
        previous = before + unit if before >= 0 else 0
        hi = previous + _LIVE_MAX_BYTES + unit
        after = min(next(_aligned_positions(block, eol, hit, hi, unit, phase), len(block))
                    for eol in (cr, lf))
        if after == len(block):
            continue  # Oversized or unfinished at the observed end.
        codec = 'utf-8-sig' if encoding == 'utf-8' and base == previous == 0 else encoding
        text = block[previous:after].decode(codec, errors='replace')
        if len(text) < MAX_LINE and BOUNDARY.match(text):
            stop = after + unit
            pending_cr = block[after:stop] == cr
            if pending_cr and block.startswith(lf, stop):
                stop += unit
                pending_cr = False
            return stop, pending_cr
    return None


def _latest_utf8_reset(stream, limit, cancelled):
    """Compatibility path: use overlapping blocks, looking backward to BOF if needed."""
    end = limit
    while end:
        check_cancelled(cancelled)
        start = max(0, end - _LIVE_BLOCK)
        left = max(0, start - _LIVE_MAX_BYTES - 1)
        right = min(limit, end + _LIVE_MAX_BYTES + 1)
        stream.seek(left)
        block = _read_exact(stream, right - left)
        reset = _find_live_reset(block, base=left, encoding='utf-8', cancelled=cancelled,
                                 start=start - left, end=end - left)
        if reset is not None:
            return left + reset[0]
        end = start
    return 0


def _utf8_position(stream, stop, cancelled):
    """Count prefix terminators without decoding; absolute line numbers stay stable."""
    stream.seek(0)
    count, pending_cr = 0, False
    while stop:
        check_cancelled(cancelled)
        block = _read_exact(stream, min(_LIVE_BLOCK, stop))
        count += block.count(b'\n')
        if b'\r' in block:
            count += block.count(b'\r') - block.count(b'\r\n')
        if pending_cr and block.startswith(b'\n'):
            count -= 1
        pending_cr = block.endswith(b'\r')
        stop -= len(block)
    return count, pending_cr


def _live_decoder(encoding):
    return codecs.getincrementaldecoder(encoding)(errors='replace') if encoding.startswith('utf-16') else None


def _scan_live_blocks(blocks, *, limit, checkpoint, on_event, cancelled):
    encoding = checkpoint.encoding
    decoder = _live_decoder(encoding) if encoding is not None else None
    if decoder is not None:
        decoder.setstate(checkpoint.decoder)
    mission = _LiveMission(checkpoint)
    framer = _LiveFramer(checkpoint)
    for block in blocks:
        check_cancelled(cancelled)
        if not block:
            continue
        if encoding is None:
            block = framer.partial + block
            if block in (b'\xff', b'\xfe'):
                # Only one BOM byte is observed. Carry it without opening BOF again.
                framer.partial = block
                continue
            encoding = 'utf-16' if block[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else 'utf-8'
            decoder = _live_decoder(encoding)
            framer.partial = b''
        if decoder is not None:
            block = decoder.decode(block).encode('utf-8')
        for number, line in framer.feed(block):
            if on_event is not None:
                check_cancelled(cancelled)
            mission.observe(number, line, on_event)
    check_cancelled(cancelled)
    return LiveCheckpoint(offset=limit, encoding=encoding,
                          decoder=decoder.getstate() if decoder is not None else checkpoint.decoder,
                          line_number=framer.line_number, pending_cr=framer.pending_cr,
                          partial=framer.partial, mission=mission.state(), anchor=checkpoint.anchor), mission.row()


def scan_live_bytes(data: bytes, *, start=0, checkpoint=None, prefix=b'', on_event=None,
                    cancelled=None, replay=False):
    """Consume an immutable, contiguous staged range beginning at absolute byte ``start``.

    A nonzero cold start needs the same generation's two BOF bytes and a
    complete hard reset in the supplied range. Otherwise return ``(None, None)``
    for bounded BOF replay, which can take multiple batches. A cold start is
    silent unless the caller explicitly enables replay from BOF; a suffix
    never replays events. The scanner never opens or consults the source.

    Each accepted chain freezes an absolute byte ``anchor``: marker and event
    line numbers are physical lines relative to that anchor, with BOF at 0.
    Commit the checkpoint and buffered events only with matching source evidence.
    """
    check_cancelled(cancelled)
    if not isinstance(data, bytes):
        raise TypeError('Live scanner requires immutable staged bytes')
    if start < 0 or (checkpoint is not None and start != checkpoint.offset):
        raise ValueError('Live staged bytes must start at the checkpoint offset')
    limit = start + len(data)
    if checkpoint is None:
        if start or not replay:
            on_event = None
        if start:
            if len(prefix) != 2:
                return None, None
            encoding = {codecs.BOM_UTF16_LE: 'utf-16-le', codecs.BOM_UTF16_BE: 'utf-16-be'}.get(prefix, 'utf-8')
            reset = _find_live_reset(data, base=start, encoding=encoding, cancelled=cancelled)
            if reset is None:
                return None, None
            skip, pending_cr = reset
            checkpoint = LiveCheckpoint(offset=start + skip, encoding=encoding, decoder=(b'', 0),
                                        pending_cr=pending_cr, anchor=start + skip)
            data = data[skip:]
        else:
            checkpoint = LiveCheckpoint(anchor=0)
    blocks = (data[i:i + _LIVE_BLOCK] for i in range(0, len(data), _LIVE_BLOCK))
    return _scan_live_blocks(blocks, limit=limit, checkpoint=checkpoint,
                             on_event=on_event, cancelled=cancelled)


def scan_live_delta(stream, *, limit, checkpoint=None, on_event=None, cancelled=None):
    """Legacy frozen-stream scanner. Preserve absolute file line numbers.

    Only use an already staged stream. A cold scan here may read large ranges;
    use scan_live_bytes for bounded cold start and incremental BOF fallback.
    """
    check_cancelled(cancelled)
    if checkpoint is None:
        checkpoint = LiveCheckpoint()
        on_event = None
        if limit >= 2:
            stream.seek(0)
            prefix = _read_exact(stream, 2)
            if prefix not in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
                offset = _latest_utf8_reset(stream, limit, cancelled)
                line_number, pending_cr = _utf8_position(stream, offset, cancelled) if offset else (0, False)
                checkpoint = LiveCheckpoint(offset=offset, encoding='utf-8', line_number=line_number,
                                            pending_cr=pending_cr)
    if limit < checkpoint.offset:
        raise ValueError('Live scan requires a new checkpoint after truncation')
    if limit == checkpoint.offset:
        return checkpoint, _LiveMission(checkpoint).row()

    def blocks():
        stream.seek(checkpoint.offset)
        for offset in range(checkpoint.offset, limit, _LIVE_BLOCK):
            check_cancelled(cancelled)
            yield _read_exact(stream, min(_LIVE_BLOCK, limit - offset))

    return _scan_live_blocks(blocks(), limit=limit, checkpoint=checkpoint,
                             on_event=on_event, cancelled=cancelled)


def snapshot_windows(path, *, archive, cancelled=None, diagnostics=False, strict_mode=False):
    with path.open('rb') as stream:
        if not archive:
            _, row = scan_live_delta(stream, limit=stream.seek(0, 2), cancelled=cancelled)
            yield row
            return
        yield from stream_windows(stream, archive=archive, cancelled=cancelled, diagnostics=diagnostics, strict_mode=strict_mode)


def scan_snapshot(path, *, cancelled=None):
    row, = snapshot_windows(path, archive=False, cancelled=cancelled)
    return row
