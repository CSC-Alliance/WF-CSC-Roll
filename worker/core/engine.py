"""Offline Kappa and Ur archive topology; no rendering or alert side effects."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from .lp_topology import Bits, decode_graph, galleon_table, unpack
from .placement import place
from .scan import scan_live_bytes, scan_live_delta, scan_snapshot, snapshot_windows, stream_windows

ASSETS = Path(__file__).resolve().parents[1] / 'assets'
GALLEON = 'Grineer/GrineerGalleonDisruption'
UR_NODE = 'ClanNode16'
VERTICAL_17 = 'galleon.vertical_17'
ENDS = (
    ('/Lotus/Levels/GrineerGalleon/GrnIntermediateOne', 0, '/Layer9/GrnPortal12x5m0'),
    ('/Lotus/Levels/GrineerGalleon/GrnIntermediateSeven', 0, 'GrnPortal12x5m0'),
)
SIGNATURE = frozenset((asset, port) for asset, port, _ in ENDS)
DIRECT_17 = 'galleon.direct_17'
SPECIFIED_74 = 'galleon.specified_74'
DIRECT_78 = 'galleon.direct_78'
UPPER_78 = 'galleon.upper_78'
RULE_NAMES = {VERTICAL_17: '【Kappa：竖开17】', DIRECT_17: '【Kappa：任意壹柒】', SPECIFIED_74: '【Kappa：指定柒肆】',
              DIRECT_78: '【Kappa：任意78】', UPPER_78: '【Kappa：上开柒捌】'}
DIRECT_17_ASSETS = frozenset(asset for asset, _, _ in ENDS)
EIGHT = '/Lotus/Levels/GrineerGalleon/GrnIntermediateEight'
FOUR = '/Lotus/Levels/GrineerGalleon/GrnIntermediateFour'
# Last settled Kappa reference round: same local ports, independent of tree direction.
UPPER_78_ENDS = ((ENDS[1][0], 1, 'GrnPortal6x4m0'), (EIGHT, 2, 'GrnPortal6x4m1'))
UPPER_78_SIGNATURE = frozenset((asset, port) for asset, port, _ in UPPER_78_ENDS)
# The final reference round and its reverse agree on the same two local ports.
SPECIFIED_74_ENDS = ((ENDS[1][0], 1, 'GrnPortal6x4m0'), (FOUR, 3, 'GrnPortal6x4m1'))
SPECIFIED_74_SIGNATURE = frozenset((asset, port) for asset, port, _ in SPECIFIED_74_ENDS)
DIRECT_78_ASSETS = frozenset((ENDS[1][0], EIGHT))
NUMBERED_TILES = {ENDS[0][0]: 1, FOUR: 4, ENDS[1][0]: 7, EIGHT: 8}
# The authored Galleon Disruption catalog lists these under Exits (group 4).
# They identify a room, not a trigger or a player/extraction coordinate.
EXIT_ASSETS = frozenset('/Lotus/Levels/GrineerGalleon/' + name
                        for name in ('GrnExitOne', 'GrnExitThree'))


def identify_room_landmarks(rooms, spawn_assets):
    """Classify verified room instances without using connection-rule matches."""
    landmarks = []
    for room in rooms:
        asset = room['asset']
        identity = dict(room=room['index'], precision='room')
        if asset in NUMBERED_TILES:
            landmarks.append(dict(identity, kind='tile', tile=NUMBERED_TILES[asset]))
        elif room['index'] == 0 and room['parent'] is None and asset in spawn_assets:
            landmarks.append(dict(identity, kind='spawn'))
        elif asset in EXIT_ASSETS:
            landmarks.append(dict(identity, kind='extraction'))
    return landmarks


def _connected_ports(nodes):
    occupied = set()
    for child, room in enumerate(nodes[1:], 1):
        ports = ((room['parent'], room['parent_port']), (child, room['child_port']))
        if any(key in occupied for key in ports):
            raise ValueError('Duplicate port connection')
        occupied.update(ports)
        yield ports


def identify_presets(nodes):
    matches = []
    for ports in _connected_ports(nodes):
        signature = frozenset((nodes[index]['asset'], port) for index, port in ports)
        assets = frozenset(asset for asset, _ in signature)
        if assets == DIRECT_17_ASSETS:
            rules = (VERTICAL_17, DIRECT_17) if signature == SIGNATURE else (DIRECT_17,)
        elif assets == DIRECT_78_ASSETS:
            rules = (UPPER_78, DIRECT_78) if signature == UPPER_78_SIGNATURE else (DIRECT_78,)
        elif signature == SPECIFIED_74_SIGNATURE:
            rules = (SPECIFIED_74,)
        else:
            continue
        for rule in rules:
            matches.append(dict(rule=rule, name=RULE_NAMES[rule], rooms=[index for index, _ in ports]))
    return matches


class Engine:
    def __init__(self):
        catalog_bytes = (ASSETS / 'galleon.json').read_bytes()
        if sha256(catalog_bytes).hexdigest() != '18dba39aa6e5950a4037b4dbaa2c78b61331ddf638951d65747cd1d3bef3fb01':
            raise ValueError('Galleon catalog failed integrity check')
        catalog = json.loads(catalog_bytes)
        self.table = galleon_table(catalog)
        self.spawn_assets = frozenset(entry['asset'] for entry in self.table['spawns'])
        self.descriptors = {d['path'].removesuffix('.level'): d
                            for d in catalog['candidate_spawn'] + catalog['candidate_tiles']}
        for asset, port, name in (*ENDS, *UPPER_78_ENDS, *SPECIFIED_74_ENDS):
            if self.descriptors[asset]['portal_details'][port]['name'] != name:
                raise ValueError('Verified preset portal identity changed')

    def assess(self, snapshot, *, cancelled=None):
        return self.assess_record(scan_snapshot(snapshot, cancelled=cancelled))

    def assess_stream(self, stream, *, cancelled=None):
        row, = stream_windows(stream, archive=False, cancelled=cancelled)
        return self.assess_record(row)

    def assess_increment(self, stream, *, limit, checkpoint=None, on_event=None, cancelled=None):
        """Return a tentative live checkpoint and its final assessed row.

        Events carry raw rows to avoid treating transient layouts as confirmed.
        The caller should stage events until it has verified source continuity.
        """
        checkpoint, row = scan_live_delta(stream, limit=limit, checkpoint=checkpoint,
                                          on_event=on_event, cancelled=cancelled)
        return checkpoint, self.assess_record(row)

    def assess_live_bytes(self, data: bytes, *, start=0, checkpoint=None, prefix=b'',
                          on_event=None, cancelled=None, replay=False):
        """Assess staged bytes; ``(None, None)`` requests incremental BOF replay."""
        checkpoint, row = scan_live_bytes(data, start=start, checkpoint=checkpoint, prefix=prefix,
                                          on_event=on_event, cancelled=cancelled, replay=replay)
        return checkpoint, self.assess_record(row) if row is not None else None

    def collect_archive(self, snapshot, collect, *, cancelled=None, on_skipped=None):
        windows = snapshot_windows(snapshot, archive=True, cancelled=cancelled, diagnostics=on_skipped is not None)
        return self._collect(windows, collect, on_skipped=on_skipped)

    def collect_archive_stream(self, stream, collect, *, cancelled=None):
        return self._collect(stream_windows(stream, archive=True, cancelled=cancelled), collect)

    def _collect(self, windows, collect, *, on_skipped=None):
        """Count identity windows, forwarding compact candidates one at a time."""
        scanned = 0
        with closing(windows):
            for scanned, row in enumerate(windows, 1):
                scope = self._scope_status(row, archive=True) if row['status'] == 'identified' else None
                if row['status'] == 'identified' and scope is None:
                    collect(scanned, row)
                elif on_skipped is not None:
                    on_skipped(row, scope)
        return scanned

    def _scope_status(self, row, *, archive=False):
        verified_generator = row['generator'] == GALLEON and row['mode'] in (None, 'MT_ARTIFACT')
        if row['arbitration'] or row['node'] != 'SolNode177':
            return 'out_of_scope'
        if not verified_generator:
            return 'unverified_kappa_generator'
        return None

    def assess_record(self, row, *, archive=False):
        if row['status'] != 'identified':
            return row
        identity = {k: row[k] for k in ('node', 'arbitration', 'generator')}
        if status := self._scope_status(row, archive=archive):
            return dict(identity, status=status)
        try:
            graph = decode_graph(Bits(unpack(row['code'])), self.table)
            nodes = graph['nodes']
            if len(nodes) < 2:
                raise ValueError('Missing room connections')
            matches = identify_presets(nodes)
            result = place(dict(graph, code=row['code']), self.descriptors)
        except (ValueError, KeyError, IndexError):
            return dict(identity, status='unverified_layout')
        if not archive and 'anchor' in row:
            identity['anchor'] = row['anchor']
        return dict(identity, status='topology_ready', rooms=result['nodes'],
                    mission_marker=row['mission_marker'], layout_code=row['code'],
                    suffix_bits=graph['suffix_bits'], matches=matches,
                    highlight_rooms=sorted({room for match in matches for room in match['rooms']}),
                    room_landmarks=identify_room_landmarks(result['nodes'], self.spawn_assets))
