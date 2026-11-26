"""Offline Kappa topology and rule evaluation; no rendering or alert side effects."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from .lp_topology import Bits, decode_graph, galleon_table, unpack
from .placement import place
from .scan import scan_snapshot, snapshot_windows, stream_windows

ASSETS = Path(__file__).resolve().parents[1] / 'assets'
GALLEON = 'Grineer/GrineerGalleonDisruption'
VERTICAL_17 = 'galleon.vertical_17'
ENDS = (
    ('/Lotus/Levels/GrineerGalleon/GrnIntermediateOne', 0, '/Layer9/GrnPortal12x5m0'),
    ('/Lotus/Levels/GrineerGalleon/GrnIntermediateSeven', 0, 'GrnPortal12x5m0'),
)
SIGNATURE = frozenset((asset, port) for asset, port, _ in ENDS)
DIRECT_78 = 'galleon.direct_78'
RULE_NAMES = {VERTICAL_17: '【Kappa：竖开17】', DIRECT_78: '【Kappa：任意78】'}
EIGHT = '/Lotus/Levels/GrineerGalleon/GrnIntermediateEight'
DIRECT_78_ASSETS = frozenset((ENDS[1][0], EIGHT))


def identify_presets(nodes):
    occupied = set()
    matches = []
    for child, room in enumerate(nodes[1:], 1):
        parent = room['parent']
        ports = ((parent, room['parent_port']), (child, room['child_port']))
        if any(key in occupied for key in ports):
            raise ValueError('Duplicate port connection')
        occupied.update(ports)
        signature = frozenset((nodes[index]['asset'], port) for index, port in ports)
        if signature == SIGNATURE:
            rule = VERTICAL_17
        elif frozenset(asset for asset, _ in signature) == DIRECT_78_ASSETS:
            rule = DIRECT_78
        else:
            continue
        matches.append(dict(rule=rule, name=RULE_NAMES[rule], rooms=[parent, child]))
    return matches


class Engine:
    def __init__(self):
        catalog_bytes = (ASSETS / 'galleon.json').read_bytes()
        if sha256(catalog_bytes).hexdigest() != '18dba39aa6e5950a4037b4dbaa2c78b61331ddf638951d65747cd1d3bef3fb01':
            raise ValueError('Galleon catalog failed integrity check')
        catalog = json.loads(catalog_bytes)
        self.table = galleon_table(catalog)
        self.descriptors = {d['path'].removesuffix('.level'): d
                            for d in catalog['candidate_spawn'] + catalog['candidate_tiles']}
        for asset, port, name in ENDS:
            if self.descriptors[asset]['portal_details'][port]['name'] != name:
                raise ValueError('Verified preset portal identity changed')
        self.special = json.loads((ASSETS / 'special.json').read_bytes())['nodes']

    def assess(self, snapshot, *, cancelled=None):
        return self.assess_record(scan_snapshot(snapshot, cancelled=cancelled))

    def assess_stream(self, stream, *, cancelled=None):
        row, = stream_windows(stream, archive=False, cancelled=cancelled)
        return self.assess_record(row)

    def collect_archive(self, snapshot, collect, *, cancelled=None):
        return self._collect(snapshot_windows(snapshot, archive=True, cancelled=cancelled), collect)

    def collect_archive_stream(self, stream, collect, *, cancelled=None):
        return self._collect(stream_windows(stream, archive=True, cancelled=cancelled), collect)

    def _collect(self, windows, collect):
        """Count identity windows, forwarding compact candidates one at a time."""
        scanned = 0
        with closing(windows):
            for scanned, row in enumerate(windows, 1):
                if row['status'] == 'identified' and self._scope_status(row) is None:
                    collect(scanned, row)
        return scanned

    def _scope_status(self, row):
        if row['arbitration']:
            return 'special_arbitration_pending' if row['node'] in self.special else 'out_of_scope'
        if row['node'] != 'SolNode177':
            return 'out_of_scope'
        if row['generator'] != GALLEON or row['mode'] not in (None, 'MT_ARTIFACT'):
            return 'unverified_kappa_generator'
        return None

    def assess_record(self, row):
        if row['status'] != 'identified':
            return row
        identity = {k: row[k] for k in ('node', 'arbitration', 'generator')}
        if status := self._scope_status(row):
            return dict(identity, status=status)
        try:
            graph = decode_graph(Bits(unpack(row['code'])), self.table)
            if len(graph['nodes']) < 2:
                raise ValueError('Missing room connections')
            # One connection per port and reciprocal portal-type checks.
            matches = identify_presets(graph['nodes'])
            result = place(dict(graph, code=row['code']), self.descriptors)
        except (ValueError, KeyError, IndexError):
            return dict(identity, status='unverified_layout')
        return dict(identity, status='topology_ready', rooms=result['nodes'],
                    mission_marker=row['mission_marker'], layout_code=row['code'],
                    suffix_bits=graph['suffix_bits'], matches=matches,
                    highlight_rooms=sorted({room for match in matches for room in match['rooms']}))
