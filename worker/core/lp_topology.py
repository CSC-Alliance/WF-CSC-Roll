#!/usr/bin/env python3
"""Offline reader for the shared Evolution Engine .lp topology segment.

Requires a per-generator asset table for graph mode, never infers missing port
counts from a screenshot or the TOC listing. The suffix is left uninterpreted.
"""

import argparse
import base64
import binascii
import json
import re
from pathlib import Path


class Bits:
    def __init__(self, data):
        self.data = data
        self.size = len(data) * 8
        self.value = int.from_bytes(data, 'big')
        self.pos = 0

    def take(self, width):
        if not 0 <= width <= 32:
            raise ValueError(f'invalid field width: {width}')
        self.pos += width
        if self.pos > self.size:
            raise ValueError(f'truncated field at bit {self.pos - width}')
        return (self.value >> (self.size - self.pos)) & ((1 << width) - 1)


def unpack(code):
    if not re.fullmatch(r'[A-Za-z0-9+\-]+', code):
        raise ValueError('expected one unpadded layout code, not a path or compound identifier')
    try:
        raw = base64.b64decode(code + '=' * (-len(code) % 4), altchars=b'+-', validate=True)
    except binascii.Error as exc:
        raise ValueError('invalid layout code length or alphabet') from exc
    if base64.b64encode(raw, altchars=b'+-').decode().rstrip('=') != code:
        raise ValueError('noncanonical layout code')
    return raw


def count_width(count):
    if type(count) is not int or not 1 <= count <= 2**32:
        raise ValueError('entry count must be in 1..2^32')
    return (count - 1).bit_length()


def header(bits, spawn_count):
    width = 1 + bits.take(3)
    root = bits.take(count_width(spawn_count))
    if root >= spawn_count:
        raise ValueError(f'root index {root} outside spawn table')
    return {'backref_width': width, 'spawn_index': root, 'bits_read': bits.pos}


def parent_ref(bits, width, node_count):
    if bits.take(1) == 0:
        return node_count - 1
    delta = bits.take(width)
    if delta == (1 << width) - 1:
        return None
    parent = node_count - delta - 2
    if parent < 0:
        raise ValueError(f'parent outside graph at bit {bits.pos}')
    return parent


def decode_graph(bits, db):
    # spawn table is ordered by index; regular components keyed by their IDs.
    # port_count refers to the actual 0x60-stride table of the component definition.
    spawns, components, width = db['spawns'], db['components'], db['component_width']
    result = header(bits, len(spawns))
    root_asset = spawns[result['spawn_index']]
    nodes = [{'asset': root_asset['asset'], 'parent': None}]
    assets = [root_asset]
    while True:
        start = bits.pos
        parent = parent_ref(bits, result['backref_width'], len(nodes))
        if parent is None:
            break
        parent_count = assets[parent]['port_count']
        parent_port = bits.take(count_width(parent_count))
        if parent_port >= parent_count:
            raise ValueError(f'parent port outside table at bit {start}')
        child_id = bits.take(width)
        child = components.get(str(child_id))
        if child is None:
            raise ValueError(f'unknown component ID {child_id} at bit {start}')
        child_port = bits.take(count_width(child['port_count']))
        if child_port >= child['port_count']:
            raise ValueError(f'child port outside table at bit {start}')
        assets.append(child)
        nodes.append({'asset': child['asset'], 'parent': parent, 'parent_port': parent_port,
                      'component_id': child_id, 'child_port': child_port, 'bit_offset': start})
    result.update(nodes=nodes, terminator_bit=start, bits_read=bits.pos,
                  suffix_bits=bits.size - bits.pos)
    return result


def galleon_table(catalog):
    """Adapt a verified cache catalog; 5-bit component IDs for this generator only."""
    if catalog['asset'] != '/Lotus/Levels/Proc/Grineer/GrineerGalleonDisruption':
        raise ValueError('catalog is not for GrineerGalleonDisruption')
    spawns, core = catalog['candidate_spawn'], catalog['candidate_tiles']
    if [a['id'] for a in spawns] != list(range(4)) or [a['id'] for a in core] != list(range(25)):
        raise ValueError('Galleon descriptor counts or ordering changed')
    def adapt(entry):
        return {'asset': entry['path'].removesuffix('.level'), 'port_count': entry['ports']}
    return {'spawns': [adapt(a) for a in spawns], 'components': {str(a['id']): adapt(a) for a in core},
            'component_width': 5}


def corpus_gas_city_table(catalog):
    """Adapt the authored Corpus table, including group 7 straight connectors."""
    if catalog['asset'] != '/Lotus/Levels/Proc/Corpus/CorpusGasCityDisruption':
        raise ValueError('catalog is not for CorpusGasCityDisruption')
    spawns, core = catalog['candidate_spawn'], catalog['candidate_tiles']
    if [r['id'] for r in spawns] != list(range(2)) or [r['id'] for r in core] != list(range(35)):
        raise ValueError('Corpus descriptor counts or ordering changed')
    def adapt(row):
        return {'asset': row['path'].removesuffix('.level'), 'port_count': row['ports']}
    return dict(spawns=[adapt(r) for r in spawns], components={str(r['id']): adapt(r) for r in core},
                component_width=count_width(len(core)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('code')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--spawn-count', type=int, help='prefix only')
    mode.add_argument('--table', type=Path, help='JSON with spawns, components and component_width')
    mode.add_argument('--galleon-catalog', type=Path, help='JSON emitted by asset_galleon_catalog.py')
    mode.add_argument('--corpus-catalog', type=Path, help='Corpus Gas City Disruption catalog JSON')
    args = parser.parse_args()
    try:
        bits = Bits(unpack(args.code))
        if args.spawn_count is not None:
            result = header(bits, args.spawn_count)
            result['next_parent'] = parent_ref(bits, result['backref_width'], 1)
            result['bits_read'] = bits.pos
        else:
            path = args.galleon_catalog or args.corpus_catalog or args.table
            db = json.loads(path.read_text(encoding='utf-8-sig'))
            if args.galleon_catalog:
                db = galleon_table(db)
            elif args.corpus_catalog:
                db = corpus_gas_city_table(db)
            if type(db['component_width']) is not int or not 1 <= db['component_width'] <= 32:
                raise ValueError('component_width must be in 1..32')
            result = decode_graph(bits, db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(2, f'lp_topology: {exc}\n')


if __name__ == '__main__':
    main()
