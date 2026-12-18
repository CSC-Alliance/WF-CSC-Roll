"""Research-only X/Z projection of near-horizontal collision triangles for one Kappa layout."""
import argparse
from collections import defaultdict
import hashlib
import json
from math import ceil, floor, hypot
from pathlib import Path

from core.lp_topology import Bits, decode_graph, galleon_table, unpack
from core.placement import place, point

ROOT = Path(__file__).resolve().parent


def collision_cells(meshes, transform):
    cells = defaultdict(set)
    triangles = 0
    for mesh in meshes:
        vertices = [point(p, transform) for p in mesh['positions']]
        idx = mesh['indices']
        if len(idx) % 3 or any(type(i) is not int or not 0 <= i < len(vertices) for i in idx):
            raise ValueError('Invalid triangle index buffer')
        for i, j, k in zip(idx[::3], idx[1::3], idx[2::3]):
            a, b, c = (vertices[n] for n in (i, j, k))
            ux, uy, uz = (v - w for v, w in zip(b, a))
            vx, vy, vz = (v - w for v, w in zip(c, a))
            area = ux * vz - uz * vx
            if abs(area) < .001 or abs(area) < hypot(uy*vz-uz*vy, ux*vy-uy*vx):
                continue
            triangles += 1
            for z in range(floor(min(a[2], b[2], c[2])), ceil(max(a[2], b[2], c[2]))):
                for x in range(floor(min(a[0], b[0], c[0])), ceil(max(a[0], b[0], c[0]))):
                    dx, dz = x + .5 - a[0], z + .5 - a[2]
                    u = (dx*vz - dz*vx) / area
                    v = (ux*dz - uz*dx) / area
                    if min(u, v, 1-u-v) >= -1e-9:
                        cells[z, x].add(floor((a[1] + u*uy + v*vy) / 2))
    return triangles, cells


def runs(cells):
    rows = []
    for (z, x), layers in sorted(cells.items()):
        heights = sorted(layers)
        if rows and rows[-1][0] == z and rows[-1][2] + 1 == x and rows[-1][3] == heights:
            rows[-1][2] = x
        else:
            rows.append([z, x, x, heights])
    return rows


def build(collision_path, *, layout=None):
    raw = collision_path.read_bytes()
    collision = json.loads(raw)
    catalog = json.loads((ROOT / 'assets/galleon.json').read_bytes())
    if collision['schema_version'] != 1 or collision['catalog_sha256'] != catalog['sha256']:
        raise ValueError('Collision catalog version mismatch')
    if layout is None:
        code = json.loads((ROOT / 'tests/vertical17.json').read_bytes())['code']
        descriptors = {row['path'].removesuffix('.level'): row
                       for row in catalog['candidate_spawn'] + catalog['candidate_tiles']}
        graph = decode_graph(Bits(unpack(code)), galleon_table(catalog))
        placed = place(dict(graph, code=code), descriptors)['nodes']
    else:
        placed = layout['rooms']
    rooms = []
    for room in placed:
        meshes = collision['rooms'].get(room['asset'], [])
        ts, cells = collision_cells(meshes, room['room_to_spawn'])
        rooms.append(dict(id=room['index'], asset=room['asset'].rsplit('/', 1)[-1],
                          triangles=ts, cells=len(cells), multilayer_cells=sum(len(y)>1 for y in cells.values()),
                          spans=runs(cells)))
    return dict(schema=1, source_sha256=hashlib.sha256(raw).hexdigest(), catalog_sha256=catalog['sha256'],
                scope='collision surface samples only; not walkability or game minimap',
                grid='X/Z cell centers at integer+0.5; Y buckets [2*k, 2*k+2)',
                span_format='[z_cell, first_x_cell, last_x_cell_inclusive, sorted_y_buckets]', rooms=rooms)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('collision', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    report = build(args.collision)
    with args.output.open('x', encoding='utf-8', newline='\n') as out:
        out.write(json.dumps(report, separators=(',', ':'), allow_nan=False) + '\n')
