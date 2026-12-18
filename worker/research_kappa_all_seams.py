"""Audit the 21-room Kappa fixture's navigation candidates at every portal."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from core.lp_topology import Bits, decode_graph, galleon_table, unpack
from core.placement import inverse_rigid, mul, place, point
from research_kappa_quads import at, convex_plane
from research_kappa_seam import COLUMNS, ROOT, probe, surfaces


def in_window(poly, side):
    coords = list(zip(*[(x, y, side*z) for x, y, z in poly]))
    return all(min(values) <= hi and max(values) >= lo for values, (lo, hi) in
               zip(coords, ((-1, 1), (-2.5, .25), (0, 4))))


def sample(mesh, matrix, side):
    vertices = [point(v, matrix) for v in mesh['positions']]
    triangles, quads, excluded = [], [], []
    for index, face in enumerate(mesh['polygons']):
        if any(type(i) is not int or not 0 <= i < len(vertices) for i in face):
            raise ValueError('Invalid navigation index')
        poly = [vertices[i] for i in face]
        if not in_window(poly, side):
            continue
        if len(face) == 3:
            triangles.append(face)
        elif len(face) == 4:
            plane = convex_plane(poly)
            if plane is not None:
                quads.append((poly, plane))
            else:
                excluded.append(index)
    rows = []
    for column in probe(list(surfaces(vertices, triangles)), side):
        x, tri = column['x'], column['nearest']
        mixed = tri
        limit = round(abs(tri['z'])*20) if tri else 80
        for i in range(1, limit+1):
            z = side*i/20
            ys = set(at(quads, x, z))
            if ys:
                if tri and z == tri['z']:
                    ys.update(tri['y_candidates'])
                mixed = dict(z=z, y_candidates=sorted(ys))
                break
        rows.append(dict(x=x, triangles=tri, combined=mixed))
    return dict(rows=rows, quad_window_admitted=len(quads), quad_window_excluded=excluded,
                unresolved_records=mesh['unresolved_records'])


def compare(parent, child, key):
    rows = []
    for a,b in zip(parent['rows'], child['rows']):
        p,q = a[key], b[key]
        rows.append(dict(x=a['x'], probe_separation=round(q['z']-p['z'],6) if p and q else None,
                         child_minus_parent_y=sorted({round(y-x,6) for y in q['y_candidates']
                                                     for x in p['y_candidates']}) if p and q else []))
    return rows


def build(path, *, layout=None):
    raw = path.read_bytes()
    nav = json.loads(raw)
    catalog = json.loads((ROOT/'assets/galleon.json').read_bytes())
    if (nav['schema_version'], nav['asset'], nav['catalog_sha256']) != (1, catalog['asset'], catalog['sha256']):
        raise ValueError('Navigation catalog mismatch')
    fixture = json.loads((ROOT/'tests/vertical17.json').read_bytes())
    code = fixture['code']
    desc = {r['path'].removesuffix('.level'):r for batch in ('candidate_spawn','candidate_tiles') for r in catalog[batch]}
    rooms = (place(dict(decode_graph(Bits(unpack(code)), galleon_table(catalog)), code=code), desc)['nodes']
             if layout is None else layout['rooms'])
    seams = []
    for child in rooms[1:]:
        parent = rooms[child['parent']]
        door = desc[parent['asset']]['portal_details'][child['parent_port']]['matrix_rows']
        frame = inverse_rigid(mul(door, parent['room_to_spawn']))
        left,right = [sample(nav['rooms'][r['asset']], mul(r['room_to_spawn'],frame), side)
                      for r,side in ((parent,-1),(child,1))]
        tri, mixed = (compare(left,right,key) for key in ('triangles','combined'))
        n = sum(m['probe_separation'] is not None for m in mixed)
        status = ('none','partial','partial','all_columns')[n]
        seams.append(dict(parent=parent['index'], child=child['index'], ports=[child['parent_port'],child['child_port']],
                          status=status, triangles=tri, combined=mixed, parent_side=left, child_side=right))
    if layout is None and len(seams) != fixture['rooms']-1:
        raise ValueError('Unexpected fixture room count')
    return dict(schema=1, nav_sha256=sha256(raw).hexdigest(), catalog_sha256=catalog['sha256'],
                scope='near-horizontal floor candidates sampled in parent door frame; no walkability inference',
                sampling=dict(x=COLUMNS, depth_step=.05, depth_limit=4, y_window=[-2.5,.25],
                              quad_window='bounding box intersects sampling box, not face intersection'),
                summary=dict(coverage=dict(Counter(s['status'] for s in seams)),
                             changed_by_quads=sum(s['triangles']!=s['combined'] for s in seams)), seams=seams)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('navigation', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = build(args.navigation)
    with args.output.open('x',encoding='utf-8',newline='\n') as f:
        f.write(json.dumps(result,indent=2,allow_nan=False)+'\n')
