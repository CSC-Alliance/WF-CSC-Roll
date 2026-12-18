"""Compare local navigation triangles and collision surfaces at the 4–8 Kappa seam."""
import argparse
from hashlib import sha256
import json
from math import hypot
from pathlib import Path

from core.lp_topology import Bits, decode_graph, galleon_table, unpack
from core.placement import inverse_rigid, mul, place, point

ROOT = Path(__file__).resolve().parent
COLUMNS = (-1.0, 0.0, 1.0)


def surfaces(vertices, faces):
    for face in faces:
        if len(face) != 3:
            continue
        if any(type(i) is not int or not 0 <= i < len(vertices) for i in face):
            raise ValueError('Bad vertex reference')
        a, b, c = (vertices[i] for i in face)
        ux, uy, uz = (v - p for v, p in zip(b, a))
        vx, vy, vz = (v - p for v, p in zip(c, a))
        area = ux * vz - uz * vx
        if abs(area) >= .001 and abs(area) >= hypot(uy*vz-uz*vy, ux*vy-uy*vx):
            yield a, (ux, uy, uz), (vx, vy, vz), area


def probe(triangles, side):
    rows = []
    for x in COLUMNS:
        best = None
        for i in range(1, 81):
            z = side * i / 20
            heights = set()
            for (ax, ay, az), (ux, uy, uz), (vx, vy, vz), area in triangles:
                dx, dz = x-ax, z-az
                u, v = (dx*vz-dz*vx)/area, (ux*dz-uz*dx)/area
                if min(u, v, 1-u-v) >= -1e-8:
                    y = ay + u*uy + v*vy
                    if -2.5 <= y <= .25:
                        heights.add(round(y, 6))
            if heights:
                best = dict(z=z, y_candidates=sorted(heights))
                break
        rows.append(dict(x=x, nearest=best))
    return rows


def build(nav_file, collision_file):
    files = [p.read_bytes() for p in (nav_file, collision_file)]
    nav, collision = map(json.loads, files)
    catalog = json.loads((ROOT/'assets/galleon.json').read_bytes())
    if any(a['catalog_sha256'] != catalog['sha256'] or a['schema_version'] != 1 for a in (nav, collision)):
        raise ValueError('Asset version mismatch')
    if nav['asset'] != catalog['asset']:
        raise ValueError('Wrong navigation source')
    code = json.loads((ROOT/'tests/vertical17.json').read_bytes())['code']
    descriptors = {r['path'].removesuffix('.level'): r
                   for key in ('candidate_spawn','candidate_tiles') for r in catalog[key]}
    graph = decode_graph(Bits(unpack(code)), galleon_table(catalog))
    rooms = place(dict(graph, code=code), descriptors)['nodes']
    a, b = rooms[4], rooms[8]
    if (b['parent'], b['parent_port'], b['child_port']) != (4, 0, 0):
        raise ValueError('Unexpected seam')
    door = descriptors[a['asset']]['portal_details'][0]['matrix_rows']
    transform = inverse_rigid(mul(door, a['room_to_spawn']))
    report = {}
    for room, sign in ((a, -1), (b, 1)):
        local = mul(room['room_to_spawn'], transform)
        origin = point((0,0,0), local)
        if origin[2] * sign <= 0:
            raise ValueError('Room origin is not on expected seam side')
        asset = room['asset']
        nav_mesh = nav['rooms'][asset]
        nav_tris = list(surfaces([point(v, local) for v in nav_mesh['positions']], nav_mesh['polygons']))
        collision_tris = []
        for mesh in collision['rooms'][asset]:
            idx = mesh['indices']
            if len(idx) % 3:
                raise ValueError('Bad index count')
            collision_tris.extend(surfaces([point(v, local) for v in mesh['positions']],
                                           zip(idx[::3], idx[1::3], idx[2::3])))
        report[str(room['index'])] = dict(side=sign, nav=probe(nav_tris, sign), collision=probe(collision_tris, sign),
                                         nav_non_triangles=sum(len(p)!=3 for p in nav_mesh['polygons']),
                                         nav_unresolved=nav_mesh['unresolved_records'])
    comparisons = {}
    for kind in ('nav', 'collision'):
        comparisons[kind] = []
        for p, q in zip(report['4'][kind], report['8'][kind]):
            left, right = p['nearest'], q['nearest']
            comparisons[kind].append(dict(x=p['x'],
                probe_separation=round(right['z']-left['z'], 6) if left and right else None,
                child_minus_parent_y=sorted({round(y-x, 6) for x in left['y_candidates']
                                             for y in right['y_candidates']}) if left and right else []))
    return dict(schema=1, source_sha256={name:sha256(raw).hexdigest() for name,raw in zip(('nav','collision'),files)},
                catalog_sha256=catalog['sha256'], seam='4:0 -> 8:0',
                sampling=dict(door_frame='parent port, X lateral, Z depth, Y height', depth_step=.05,
                              depth_limit=4, y_window=[-2.5,.25], max_slope_deg=45, nav_triangles_only=True),
                scope='diagnostic samples, not exact gaps or traversability; no faces filled',
                rooms=report, comparisons=comparisons)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('navigation', 'collision', 'output'):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    data = build(args.navigation, args.collision)
    with args.output.open('x', encoding='utf-8', newline='\n') as file:
        file.write(json.dumps(data, indent=2, allow_nan=False)+'\n')
