"""Conservative mission-window extraction from a completed local snapshot."""
import codecs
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



_LIVE_LITERALS = (b'Game successfully connected to:', b'SS_STARTED to SS_ENDING',
                  b'TopMenu.lua: Abort', b'Cached mission name=',
                  b'SyncAutoPopulatedConsumables for mission ', b'/Lotus/Levels/Proc/')


def _positions(block, token):
    offset = block.find(token)
    while offset >= 0:
        yield offset
        offset = block.find(token, offset + len(token))


_BARE_CR = re.compile(rb'\r(?!\n)')


class _UseTextScanner(Exception):
    pass


def _live_utf8_lines(stream, cancelled):
    """Yield grammar candidates with original physical line numbers from an LF/CRLF snapshot."""
    total = 0
    while block := stream.read(1024 * 1024):
        check_cancelled(cancelled)
        if not block.endswith(b'\n'):
            block += stream.readline(MAX_LINE * 4 + 4)
            if not block.endswith(b'\n') and len(block) >= 1024 * 1024:
                raise _UseTextScanner
        if b'\r' in block and _BARE_CR.search(block):
            raise _UseTextScanner
        cursor = 0
        for hit in merge(*(_positions(block, token) for token in _LIVE_LITERALS)):
            if hit < cursor:
                continue
            start = block.rfind(b'\n', cursor, hit) + 1
            start = max(start, cursor)
            end = block.find(b'\n', hit)
            if end < 0:
                break  # Unterminated final line is never parsed.
            total += block.count(b'\n', cursor, start)
            line = block[start:end + 1]
            if len(line) <= MAX_LINE * 4 + 3:
                codec = 'utf-8-sig' if total == 0 else 'utf-8'
                if line.endswith(b'\r\n'):
                    line = line[:-2] + b'\n'
                text = line.decode(codec, errors='replace')
                if len(text) <= MAX_LINE:
                    yield total + 1, text
            total += 1
            cursor = end + 1
        total += block.count(b'\n', cursor)

def snapshot_windows(path, *, archive, cancelled=None, diagnostics=False, strict_mode=False):
    with path.open('rb') as stream:
        if not archive and not stream.peek(3).startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            try:
                row, = scan_windows(_live_utf8_lines(stream, cancelled), archive=False, numbered=True)
            except _UseTextScanner:
                stream.seek(0)
            else:
                yield row
                return
        yield from stream_windows(stream, archive=archive, cancelled=cancelled, diagnostics=diagnostics, strict_mode=strict_mode)


def scan_snapshot(path, *, cancelled=None):
    row, = snapshot_windows(path, archive=False, cancelled=cancelled)
    return row
