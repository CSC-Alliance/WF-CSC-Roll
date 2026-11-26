"""Room placement adapted from WF-MAP map_engine/galleon_placement.py."""
import math

IDENTITY = tuple(tuple(float(i == j) for j in range(4)) for i in range(4))
# Warframe.x64.exe RVA 0x64A20 installs these rows at RVA 0x28DD9F0.
MATE = tuple(tuple(v * (-1 if i in (0, 2) else 1) for v in row)
             for i, row in enumerate(IDENTITY))


def mul(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4))
                 for i in range(4))


def inverse_rigid(m):
    return tuple(tuple(m[j][i] for j in range(3)) + (0.0,) for i in range(3)) + (
        tuple(-sum(m[3][k] * m[j][k] for k in range(3)) for j in range(3)) + (1.0,),)


def point(p, m):
    return tuple(sum(p[k] * m[k][j] for k in range(3)) + m[3][j] for j in range(3))


def error(a, b):
    return max(abs(x - y) for ra, rb in zip(a, b) for x, y in zip(ra, rb))


def place(layout, descriptors):
    nodes = []
    worst_position = worst_matrix = 0.0
    for i, src in enumerate(layout['nodes']):
        asset = descriptors[src['asset']]
        out = dict(index=i, **src)
        if i == 0:
            if src['parent'] is not None:
                raise ValueError('root unexpectedly has a parent')
            world = IDENTITY
        else:
            p = src['parent']
            if not 0 <= p < i:
                raise ValueError(f'bad parent for room {i}')
            parent = nodes[p]
            pa = descriptors[parent['asset']]['portal_details'][src['parent_port']]
            ca = asset['portal_details'][src['child_port']]
            if pa['path'] != ca['path']:
                raise ValueError(f'portal type mismatch at room {i}')
            pp = mul(pa['matrix_rows'], parent['room_to_spawn'])
            cp = ca['matrix_rows']
            mating_target = mul(MATE, pp)
            world = mul(inverse_rigid(cp), mating_target)
            actual = mul(cp, world)
            position_error = math.dist(pp[3][:3], actual[3][:3])
            matrix_error = error(actual, mating_target)
            if max(position_error, matrix_error) > 0.01:
                raise ValueError(f'portal reconstruction residual too large at room {i}')
            worst_position = max(worst_position, position_error)
            worst_matrix = max(worst_matrix, matrix_error)
            out.update(portal_position=pp[3][:3], parent_portal_name=pa['name'], child_portal_name=ca['name'])
        out.update(room_to_spawn=world, room_origin=world[3][:3])
        nodes.append(out)
    return dict(code=layout['code'], portal_position_residual=worst_position,
                portal_matrix_residual=worst_matrix, nodes=nodes)

