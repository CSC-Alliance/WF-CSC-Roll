"""Compare original planar convex quadrilaterals with the triangle-only seam baseline."""
import argparse
import json
from hashlib import sha256
from math import hypot
from pathlib import Path

from research_kappa_seam import ROOT, COLUMNS, probe, surfaces
from core.lp_topology import Bits, decode_graph, galleon_table, unpack
from core.placement import inverse_rigid, mul, place, point


def convex_plane(points):
    a, b, c, d = points
    turns = []
    for p, q, r in zip(points, points[1:]+points[:1], points[2:]+points[:2]):
        turns.append((q[0]-p[0])*(r[2]-q[2]) - (q[2]-p[2])*(r[0]-q[0]))
    if not (min(turns) > 1e-6 or max(turns) < -1e-6):
        return None
    ux, uy, uz = (q-p for p, q in zip(a, b))
    vx, vy, vz = (q-p for p, q in zip(a, c))
    area = ux*vz - uz*vx
    gx, gz = (uy*vz-vy*uz)/area, (vy*ux-uy*vx)/area
    if hypot(gx, gz) > 1 or abs(a[1]+gx*(d[0]-a[0])+gz*(d[2]-a[2])-d[1]) > .001:
        return None
    return a, gx, gz, (1 if area > 0 else -1)


def at(quads, x, z):
    for polygon, (a, gx, gz, sign) in quads:
        if all(sign*((q[0]-p[0])*(z-p[2])-(q[2]-p[2])*(x-p[0])) >= -1e-8
               for p,q in zip(polygon, polygon[1:]+polygon[:1])):
            y = a[1]+gx*(x-a[0])+gz*(z-a[2])
            if -2.5 <= y <= .25:
                yield round(y, 6)


def build(nav_path, baseline_path):
    raw, old = nav_path.read_bytes(), baseline_path.read_bytes()
    nav, baseline = json.loads(raw), json.loads(old)
    catalog = json.loads((ROOT/'assets/galleon.json').read_bytes())
    if (nav['schema_version'], nav['asset'], nav['catalog_sha256']) != (1, catalog['asset'], catalog['sha256']) or sha256(raw).hexdigest() != baseline['source_sha256']['nav']:
        raise ValueError('Navigation does not match baseline')
    code = json.loads((ROOT/'tests/vertical17.json').read_bytes())['code']
    desc = {r['path'].removesuffix('.level'):r for batch in ('candidate_spawn','candidate_tiles') for r in catalog[batch]}
    rooms = place(dict(decode_graph(Bits(unpack(code)), galleon_table(catalog)), code=code), desc)['nodes']
    a, b = rooms[4], rooms[8]
    if (b['parent'], b['parent_port'], b['child_port']) != (4, 0, 0) or baseline['seam'] != '4:0 -> 8:0':
        raise ValueError('Unexpected seam')
    frame = inverse_rigid(mul(desc[a['asset']]['portal_details'][0]['matrix_rows'], a['room_to_spawn']))
    evidence = {}
    for room, side in ((a,-1),(b,1)):
        key = str(room['index'])
        mesh = nav['rooms'][room['asset']]
        matrix = mul(room['room_to_spawn'], frame)
        vertices = [point(v, matrix) for v in mesh['positions']]
        original = probe(list(surfaces(vertices, mesh['polygons'])), side)
        if original != baseline['rooms'][key]['nav']:
            raise ValueError('Triangle baseline differs')
        quads = []
        counts = dict(total=0, accepted=0, intersects_sample_window=0)
        for face in mesh['polygons']:
            if len(face) != 4:
                continue
            counts['total'] += 1
            if any(type(i) is not int or not 0 <= i < len(vertices) for i in face):
                raise ValueError('Invalid quad index')
            poly = [vertices[i] for i in face]
            plane = convex_plane(poly)
            if plane is None:
                continue
            counts['accepted'] += 1
            if max(p[0] for p in poly) < -1 or min(p[0] for p in poly) > 1 or max(side*p[2] for p in poly) < 0 or min(side*p[2] for p in poly) > 4:
                continue
            quads.append((poly,plane))
        counts['intersects_sample_window'] = len(quads)
        rows = []
        for x, tri in zip(COLUMNS, original):
            nearest = tri['nearest']
            q = None
            for i in range(1,81):
                z = side*i/20
                y = sorted(set(at(quads,x,z)))
                if y:
                    q = dict(z=z,y_candidates=y)
                    break
            candidates = [v for v in (nearest,q) if v is not None]
            combined = None
            if candidates:
                z = min(candidates,key=lambda v:abs(v['z']))['z']
                combined = dict(z=z,y_candidates=sorted({y for v in candidates if v['z']==z for y in v['y_candidates']}))
            rows.append(dict(x=x, triangles=nearest, quads=q, combined=combined))
        evidence[key] = dict(counts=counts, rows=rows)
    comparisons = []
    for parent, child in zip(evidence['4']['rows'],evidence['8']['rows']):
        row = dict(x=parent['x'])
        for kind in ('triangles','combined'):
            p,q=parent[kind], child[kind]
            row[kind] = dict(probe_separation=round(q['z']-p['z'],6), child_minus_parent_y=sorted({round(y-x,6) for y in q['y_candidates'] for x in p['y_candidates']})) if p and q else None
        comparisons.append(row)
    return dict(schema=1, seam=baseline['seam'], nav_sha256=sha256(raw).hexdigest(), baseline_sha256=sha256(old).hexdigest(),
                scope='original convex projected quads, planar within 0.001; no triangulation or gap filling; nearest grid samples only',
                sampling=baseline['sampling'] | {'nav_triangles_only':False}, rooms=evidence, comparisons=comparisons)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('navigation','baseline','output'):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    data=build(args.navigation,args.baseline)
    with args.output.open('x',encoding='utf-8',newline='\n') as f:
        f.write(json.dumps(data,indent=2,allow_nan=False)+'\n')
