"""Conservative mission-window extraction from a completed local snapshot."""
import codecs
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


def describe_window(node, mode, layouts, marker):
    if node is None:
        return {'status': 'waiting_for_identity'}
    if len(layouts) != 1:
        return {'status': 'waiting_for_layout' if not layouts else 'ambiguous_layout'}
    generator, code = next(iter(layouts))
    return dict(status='identified', node=node.removesuffix('_EliteAlert'),
                arbitration=node.endswith('_EliteAlert'), mode=mode, generator=generator, code=code,
                mission_marker=marker)


def scan_windows(lines, *, archive):
    # No identity/seed is inherited from an ended mission. Each Cached marker
    # starts an identity window; do not combine two different layouts in it.
    node = mode = None
    layouts = set()
    marker = None
    for line_number, line in enumerate(lines, 1):
        if not line.endswith('\n') or len(line) > MAX_LINE:
            continue
        line = line.rstrip('\r\n')
        if BOUNDARY.match(line):
            if archive and node is not None:
                yield describe_window(node, mode, layouts, marker)
            node = mode = None
            layouts.clear()
        elif cached := CACHED.fullmatch(line):
            if archive and node is not None:
                yield describe_window(node, mode, layouts, marker)
            candidate = cached[1]
            if node != candidate:
                mode = None
            node = candidate
            marker = line_number
            layouts.clear()
        elif sync := SYNC.match(line):
            if node == sync[2]:
                mode = sync[1]
            elif node is not None:
                if archive:
                    yield describe_window(node, mode, layouts, marker)
                node = mode = None
                layouts.clear()
        elif (layout := LAYOUT.fullmatch(line)) and node is not None:
            if layout[1].rsplit('/', 1)[-1].lower() in {'playership', 'dojo', 'relay'}:
                continue
            # Only need to distinguish a unique seed from ambiguity.
            if len(layouts) < 2:
                layouts.add(layout.groups())
    if node is not None or not archive:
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


def stream_windows(stream, *, archive, cancelled=None):
    check_cancelled(cancelled)
    bom = stream.peek(3)
    encoding = 'utf-16' if bom.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else 'utf-8-sig'
    text = TextIOWrapper(stream, encoding=encoding, errors='replace', newline=None)
    try:
        yield from scan_windows(bounded_lines(text, cancelled), archive=archive)
    finally:
        text.detach()


def snapshot_windows(path, *, archive, cancelled=None):
    with path.open('rb') as stream:
        yield from stream_windows(stream, archive=archive, cancelled=cancelled)


def scan_snapshot(path, *, cancelled=None):
    row, = snapshot_windows(path, archive=False, cancelled=cancelled)
    return row
