"""Build a self-contained Kappa collision-candidate viewer from the two audited reports."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from core.engine import RULE_NAMES, identify_presets
from core.lp_topology import Bits, decode_graph, galleon_table, unpack
from core.placement import place

ROOT = Path(__file__).resolve().parent
PALETTE = ('#80b8f0','#75ceca','#9dd4a3','#d9cf9a','#e6ae86','#cba9ed')

PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'">
<title>Kappa 分层轮廓候选 · WF-CSC-Roll</title><style>
:root{color-scheme:dark;background:#101624;color:#eef4ff;font:16px/1.5 system-ui,sans-serif}main{max-width:62rem;margin:auto;padding:clamp(12px,3vw,32px)}h1{margin:.15em 0;font-size:clamp(25px,4vw,40px)}p{margin:.45rem 0;color:#c0cde0}.brand{letter-spacing:.12em;color:#b1c9ed}.controls{display:flex;align-items:center;flex-wrap:wrap;gap:8px 20px;margin:1rem 0}label{display:inline-flex;align-items:center;gap:.5rem;min-height:44px}select{min-height:44px;padding:0 .6rem;font:inherit}input{width:20px;height:20px}:focus-visible{outline:3px solid #fce06d;outline-offset:3px}svg{display:block;width:100%;height:auto;background:#141f30;border:1px solid #40546d;border-radius:10px;box-sizing:border-box}svg g[hidden]{display:none}.pin{fill:#141f30;stroke:#c1ddff;stroke-width:1}.special{fill:#fce06d;stroke:#101624;stroke-width:.65}.tag{fill:#101624;font:700 4px system-ui;text-anchor:middle;dominant-baseline:central}summary{cursor:pointer;padding:10px 0}li{margin:.22rem 0}.gold{color:#fce06d}
</style><main><p class="brand">WF-CSC-ROLL / OFFLINE REPLAY</p><h1>Kappa 分层轮廓候选</h1><p>碰撞面按相对 Y 分组，可能包含屋顶和其他结构；不是游戏内小地图或可通行路线。</p><div class="controls"><label for="height">相对高度 <select id="height">@OPTIONS@</select></label><label><input id="seams" type="checkbox" checked>显示接缝证据</label></div>
<p id="view-state" role="status"></p>
<svg viewBox="@VIEW@" role="img" aria-labelledby="map-title map-desc"><title id="map-title">Kappa 21 房的碰撞轮廓候选</title><desc id="map-desc">X/Z 俯视，出生房高度为零。圆点为有双侧采样证据的接缝。黄色方块是竖开17的两个房间，选中任意高度仍显示。</desc>@LAYERS@<g id="seam-markers">@SEAMS@</g><g id="highlights">@MARKS@</g></svg>
<p><span class="gold">黄色方块与同色轮廓：竖开17</span> · 空心圆：接缝采样位置。接缝标记跨高度保留，不会自动补齐门缝。</p><details><summary>逐门采样证据（20 条）</summary><p>括号内是两侧最近样点的间距范围，不是门口物理宽度。未证明实局可通行。</p><ol>@EVIDENCE@</ol></details>
<script>
const height = document.querySelector('#height'), seams = document.querySelector('#seams');
function update(){
 for(const layer of document.querySelectorAll('[data-layer]')) layer.toggleAttribute('hidden', layer.dataset.layer !== height.value);
 document.querySelector('#seam-markers').toggleAttribute('hidden', !seams.checked);
 document.querySelector('#view-state').textContent = height.selectedOptions[0].textContent + ' · 竖开17标记固定显示';
}
height.addEventListener('change', update); seams.addEventListener('change', update); update();
</script></main></html>'''


def build(projection, report, *, layout=None):
    catalog = json.loads((ROOT/'assets/galleon.json').read_bytes())
    if any(a['schema'] != 1 or a['catalog_sha256'] != catalog['sha256'] for a in (projection, report)):
        raise ValueError('Mismatched report version')
    fixture = json.loads((ROOT/'tests/vertical17.json').read_bytes())
    code = fixture['code']
    graph = decode_graph(Bits(unpack(code)), galleon_table(catalog))
    descriptors = {r['path'].removesuffix('.level'):r for k in ('candidate_spawn','candidate_tiles') for r in catalog[k]}
    rooms = place(dict(graph, code=code), descriptors)['nodes']
    if layout is not None:
        from hashlib import sha256
        digest = sha256(layout['layout_code'].encode('ascii')).hexdigest()
        if any(a.get('layout_sha256') != digest for a in (projection, report)):
            raise ValueError('Mismatched layout identity')
        rooms = layout['rooms']
    ur = layout is not None and layout.get('node') == 'ClanNode16' and layout.get('arbitration') is True
    rules_by_room = defaultdict(set)
    if not ur:
        for match in identify_presets(rooms):
            for i in match['rooms']:
                rules_by_room[i].add(match['rule'])
    marked = set(rules_by_room)
    names = '、'.join(RULE_NAMES[r] for r in RULE_NAMES if any(r in rules for rules in rules_by_room.values()))
    rule_status = '命中：' + names if names else ('本样本不评估 Kappa 规则' if ur else '未命中 Kappa 预设')
    if [r['id'] for r in projection['rooms']] != list(range(len(rooms))) or len(report['seams']) != len(rooms)-1:
        raise ValueError('Incomplete fixture')
    layers = defaultdict(lambda: defaultdict(list))
    bounds = []
    for source, room in zip(projection['rooms'], rooms):
        i = room['index']
        if source['asset'] != room['asset'].rsplit('/',1)[-1]:
            raise ValueError('Room descriptor mismatch')
        for z,x0,x1,ys in source['spans']:
            if not ys or x1 < x0 or any(type(v) is not int for v in (z,x0,x1,*ys)):
                raise ValueError('Invalid span')
            bounds.extend(((x0,z),(x1+1,z+1)))
            span = f'M{x0},{z}h{x1-x0+1}v1H{x0}Z'
            layers['all'][i].append(span)
            for y in ys:
                layers[y][i].append(span)
    shapes, options = [], ['<option value="all">全部高度（叠加）</option>']
    for layer in ['all', *sorted(layers.keys()-{'all'})]:
        paths = []
        if layer != 'all':
            options.append(f'<option value="{layer}">Y ∈ [{2*layer}, {2*layer+2})</option>')
        for i, spans in sorted(layers[layer].items(),key=lambda x:x[0] in marked):
            color = '#fce06d' if i in marked else ('#86a8d0' if layer == 'all' else PALETTE[layer % len(PALETTE)])
            paths.append(f'<path data-room="{i}" d="{"".join(spans)}" fill="{color}" fill-opacity=".82"/>')
        hidden = '' if layer == 'all' else ' hidden="hidden"'
        shapes.append(f'<g data-layer="{layer}"{hidden}>{"".join(paths)}</g>')
    pins, evidence = [], []
    for row, room in zip(report['seams'],rooms[1:]):
        identity = (room['parent'],room['index'],[room['parent_port'],room['child_port']])
        if identity != (row['parent'],row['child'],row['ports']):
            raise ValueError('Portal identity mismatch')
        distances = [s['probe_separation'] for s in row['combined'] if s['probe_separation'] is not None]
        if not distances:
            continue
        x,_,z = room['portal_position']
        bounds.append((x,z))
        label = f'{identity[0]}:{identity[2][0]} → {identity[1]}:{identity[2][1]}'
        text = f'{label} · {len(distances)}/3 组双侧样点 · {min(distances):.2f}–{max(distances):.2f}'
        pins.append(f'<circle class="pin" data-seam="{identity[1]}" cx="{x:.3f}" cy="{z:.3f}" r="2.2"><title>{text}</title></circle>')
        evidence.append(f'<li>{text}</li>')
    if layout is None and (len(pins) != len(report['seams']) or marked != {4,8}):
        raise ValueError('Unexpected evidence or preset identity')
    marks = []
    for i in sorted(marked):
        x,_,z = rooms[i]['room_origin']
        bounds.append((x,z))
        rules = ' '.join(sorted(rules_by_room[i]))
        label = '、'.join(RULE_NAMES[r] for r in RULE_NAMES if r in rules_by_room[i])
        marks.append(f'<g data-highlight="{i}" data-rules="{rules}" transform="translate({x:.3f} {z:.3f})"><title>{label}</title><rect class="special" x="-3" y="-3" width="6" height="6" rx=".8"/><text class="tag" y=".15">{i}</text></g>')
    xs,zs = zip(*bounds)
    view = (min(xs)-10,min(zs)-10,max(xs)-min(xs)+20,max(zs)-min(zs)+20)
    page = PAGE.replace('Kappa', 'Ur 仲裁') if ur else PAGE
    if ur:
        page = page.replace('黄色方块与同色轮廓：竖开17', 'Ur 离线研究 · 不适用 Kappa 提示规则')
    return (page.replace('@OPTIONS@',''.join(options)).replace('@VIEW@',' '.join(f'{v:.3f}' for v in view))
            .replace('@LAYERS@',''.join(shapes)).replace('@SEAMS@',''.join(pins)).replace('@MARKS@',''.join(marks))
            .replace('@EVIDENCE@',''.join(evidence))
            .replace('Kappa 21 房' if not ur else 'Ur 仲裁 21 房',
                     f'{"Ur 仲裁" if ur else "Kappa"} {len(rooms)} 房')
            .replace('逐门采样证据（20 条）', f'逐门采样证据（{len(pins)} 条）')
            .replace('竖开17标记固定显示', rule_status)
            .replace('黄色方块与同色轮廓：竖开17', '黄色方块与同色轮廓：' + rule_status)
            .replace('黄色方块是竖开17的两个房间，选中任意高度仍显示。',
                     '黄色方块标记命中房间，切换高度仍显示。' if marked else rule_status + '。'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('projection','seams','output'):
        parser.add_argument(arg,type=Path)
    args = parser.parse_args()
    page = build(json.loads(args.projection.read_bytes()),json.loads(args.seams.read_bytes()))
    with args.output.open('x',encoding='utf-8',newline='\n') as file:
        file.write(page)
