"""Supplement the verified vertical-17 fixture's room 8 from local navigation triangles."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from core.engine import Engine
from core.lp_topology import Bits, decode_graph, unpack
from core.placement import place
from research_kappa_projection import ROOT, collision_cells, runs
from research_kappa_share import build as share


def cells(room):
    return {(z, x): set(ys) for z, lo, hi, ys in room['spans'] for x in range(lo, hi+1)}


def supplement(projection, seams, nav_path, layout):
    """Fill empty cells from the audited tile's own navigation, in instance coordinates."""
    digest = sha256(layout['layout_code'].encode('ascii')).hexdigest()
    if any(a.get('layout_sha256') != digest for a in (projection, seams)):
        raise ValueError('Mismatched layout identity')
    raw = nav_path.read_bytes()
    nav = json.loads(raw)
    if (nav['schema_version'] != 1 or nav['catalog_sha256'] != projection['catalog_sha256']
            or sha256(raw).hexdigest() != seams['nav_sha256']):
        raise ValueError('Navigation evidence does not match the layout report')
    rooms = list(projection['rooms'])
    if len(rooms) != len(layout['rooms']):
        raise ValueError('Room counts differ')
    occupied = set().union(*(cells(r) for r in rooms))
    counts = {}
    for i, (base, room) in enumerate(zip(rooms, layout['rooms'])):
        if (base['id'], base['asset']) != (i, room['asset'].rsplit('/', 1)[-1]) or room['index'] != i:
            raise ValueError('Room identity mismatch')
        if room['asset'] != '/Lotus/Levels/GrineerGalleon/GrnIntermediateOne':
            continue
        mesh = nav['rooms'][room['asset']]
        geometry = dict(positions=mesh['positions'], indices=[j for face in mesh['polygons'] if len(face)==3 for j in face])
        _, candidate = collision_cells([geometry], room['room_to_spawn'])
        added = {key: ys for key, ys in candidate.items() if key not in occupied}
        if added:
            merged = cells(base) | added
            rooms[i] = dict(base, spans=runs(merged), cells=len(merged),
                            multilayer_cells=sum(len(ys)>1 for ys in merged.values()))
            occupied.update(added)
        counts[i] = len(added)
    return dict(projection, rooms=rooms), counts


def build(projection, seams, nav_path):
    raw = nav_path.read_bytes()
    nav = json.loads(raw)
    if (nav['schema_version'] != 1 or nav['catalog_sha256'] != projection['catalog_sha256']
            or sha256(raw).hexdigest() != seams['nav_sha256']):
        raise ValueError('Navigation evidence does not match the fixture')
    engine = Engine()
    code = json.loads((ROOT/'tests/vertical17.json').read_bytes())['code']
    graph = decode_graph(Bits(unpack(code)), engine.table)
    room = place(dict(graph, code=code), engine.descriptors)['nodes'][8]
    base = projection['rooms'][8]
    if (room['parent'], room['parent_port'], room['child_port']) != (4, 0, 0) or base['id'] != 8 or base['asset'] != 'GrnIntermediateOne' or not room['asset'].endswith('/'+base['asset']):
        raise ValueError('Unexpected fixture room or portal')
    mesh = nav['rooms'][room['asset']]
    geometry = dict(positions=mesh['positions'], indices=[i for face in mesh['polygons'] if len(face)==3 for i in face])
    _, candidate = collision_cells([geometry], room['room_to_spawn'])
    occupied = set().union(*(cells(r) for r in projection['rooms']))
    added = {key: ys for key, ys in candidate.items() if key not in occupied}
    merged = cells(base) | added
    rooms = list(projection['rooms'])
    rooms[8] = dict(base, spans=runs(merged), cells=len(merged),
                    multilayer_cells=sum(len(ys)>1 for ys in merged.values()))
    page = share(dict(projection, rooms=rooms), seams, navigation_supplement=True)
    return page, added


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('projection', 'seams', 'navigation', 'output'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    page, additions = build(json.loads(args.projection.read_bytes()), json.loads(args.seams.read_bytes()), args.navigation)
    with args.output.open('x', encoding='utf-8', newline='\n') as output:
        output.write(page)
    print(f'{len(additions)} previously unoccupied cells from room 8 navigation triangles')
