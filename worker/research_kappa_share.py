"""Build a shareable offline Kappa map from the audited vertical-17 fixture."""
import argparse
from collections import deque
from colorsys import hls_to_rgb
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from core.engine import RULE_NAMES
from research_kappa_layer_view import build as layer_view


PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'">
<title>Kappa · 可分享地形图</title><style>
:root{color-scheme:dark;background:#0e1420;color:#edf3ff;font:16px/1.55 system-ui,sans-serif}main{max-width:62rem;margin:auto;padding:clamp(12px,3vw,30px)}h1{font-size:clamp(24px,5vw,37px);margin:.1em 0}p{color:#b9c9dd;margin:.5rem 0}.toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin:1rem 0}button,select{font:inherit;min-height:44px;padding:.3rem .75rem;border:1px solid #657893;border-radius:7px;background:#1b293e;color:#edf3ff}button{cursor:pointer}#copy{background:#b8dcff;color:#0e1420;border-color:#b8dcff;font-weight:700}button:disabled{opacity:.65;cursor:wait}:focus-visible{outline:3px solid #f8de72;outline-offset:3px}label{display:inline-flex;align-items:center;gap:.45rem}#share-map{display:block;width:100%;height:auto;border:1px solid #40546d;border-radius:8px;box-sizing:border-box}g[hidden]{display:none}#copy-status{min-height:1.55em}summary{padding:.65rem 0;cursor:pointer}.key-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(8rem,1fr));gap:.4rem;list-style:none;padding:0}.key-list span{display:inline-block;width:1em;height:1em;margin-right:.5em;vertical-align:middle;border-radius:2px}
#height button[aria-pressed="true"]{background:#b8dcff;color:#0e1420;border-color:#b8dcff;font-weight:700}#height button:disabled{cursor:default}
.marker-pulse{transform-box:fill-box;transform-origin:center;animation:marker-pulse 2s ease-out 3 both}@keyframes marker-pulse{0%{transform:scale(.8);opacity:.7}85%,100%{transform:scale(1.8);opacity:0}}@media(prefers-reduced-motion:reduce){.marker-pulse{animation:none;display:none}}
</style><main><p>WF-CSC-ROLL / 离线样本</p><h1>Kappa · 可分享地形图</h1><p>俯视示意。碰撞轮廓尚未与游戏小地图逐项对照；重叠位置优先显示较高的候选面。</p>
<div class="toolbar"><button id="copy" type="button">复制全图</button><button id="save" type="button">保存 PNG</button></div>
<div class="toolbar" id="height" role="group" aria-label="显示高度">@HEIGHT_BUTTONS@</div>
<p id="copy-status" role="status">复制和保存始终包含全图及图内图例。</p>
@SVG@
<script>
const map = document.querySelector('#share-map');
const filter = document.querySelector('#height');
const copy = document.querySelector('#copy'), save = document.querySelector('#save');
const status = document.querySelector('#copy-status');
filter.addEventListener('click', event => {
  const button = event.target.closest('button[data-level]');
  if (!button) return;
  for (const choice of filter.querySelectorAll('button')) {
    choice.setAttribute('aria-pressed', String(choice === button));
  }
  for (const band of map.querySelectorAll('[data-band]')) {
    band.toggleAttribute('hidden', button.dataset.level !== 'all' && button.dataset.level !== band.dataset.level);
  }
});
async function fullImage(){
  const tree = map.cloneNode(true);
  tree.querySelectorAll('[hidden]').forEach(node => node.removeAttribute('hidden'));
  tree.querySelectorAll('[data-motion]').forEach(node => node.remove());
  const {width, height} = map.viewBox.baseVal;
  tree.setAttribute('width', width); tree.setAttribute('height', height);
  const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(tree)], {type:'image/svg+xml;charset=utf-8'}));
  try {
    const img = new Image(); img.src = url; await img.decode();
    const canvas = document.createElement('canvas'); canvas.width = width * 2; canvas.height = height * 2;
    canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
    return await new Promise((resolve, reject) => canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error('PNG')), 'image/png'));
  } finally { URL.revokeObjectURL(url); }
}
async function share(toClipboard){
  copy.disabled = save.disabled = true;
  status.textContent = '正在生成完整地图及图例…';
  try {
    if (toClipboard) {
      if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error('Clipboard unavailable');
      await navigator.clipboard.write([new ClipboardItem({'image/png':fullImage()})]);
      status.textContent = '已复制完整地图及图例，可以直接粘贴。';
    } else {
      const url = URL.createObjectURL(await fullImage());
      const link = document.createElement('a'); link.href = url; link.download = 'kappa-height-map.png';
      link.click(); setTimeout(() => URL.revokeObjectURL(url), 30000);
      status.textContent = '已请求保存全图 PNG。';
    }
  } catch (_) {
    status.textContent = toClipboard ? '当前浏览器未完成复制，请使用「保存 PNG」。' : '本次 PNG 生成失败。';
  } finally { copy.disabled = save.disabled = false; }
}
copy.addEventListener('click', () => share(true));
save.addEventListener('click', () => share(false));
</script></main></html>'''


def element(parent, tag, text=None, **attrs):
    child = ET.SubElement(parent, tag, {k.replace('_','-'): str(v) for k,v in attrs.items()})
    child.text = text
    return child


def interior_anchor(spans):
    """Choose the deepest occupied cell, breaking ties toward the footprint centroid."""
    cells = {(x, z) for z, lo, hi, _ in spans for x in range(lo, hi + 1)}
    if not cells:
        raise ValueError('Highlighted tile has no projected footprint')

    def neighbors(p):
        x, z = p
        return ((x-1,z), (x+1,z), (x,z-1), (x,z+1))

    depth = {p: 0 for p in cells if any(q not in cells for q in neighbors(p))}
    queue = deque(depth)
    while queue:
        p = queue.popleft()
        for q in neighbors(p):
            if q in cells and q not in depth:
                depth[q] = depth[p] + 1
                queue.append(q)
    n = len(cells)
    sx, sz = map(sum, zip(*cells))
    x, z = min(cells, key=lambda p: (-depth[p], (p[0]*n-sx)**2 + (p[1]*n-sz)**2, p))
    return x+.5, z+.5


def draw_room_markers(inner, rooms, landmarks, matches):
    """Put room labels inside footprints; no label anchor represents an in-game point."""
    room_rules = {}
    for match in matches:
        for index in match['rooms']:
            room_rules.setdefault(index, set()).add(match['rule'])
    roles = {'spawn': ('生', '出生房', '#133c33', '#9cf4d4'),
             'extraction': ('撤', '撤离房', '#49341a', '#ffdb91')}
    for mark in landmarks:
        index, kind = mark['room'], mark['kind']
        spans = rooms[index]['spans']
        if not spans:
            continue  # A room identity alone does not justify placing a label off its footprint.
        x, z = interior_anchor(spans)
        g = element(inner, 'g', transform=f'translate({x} {z})', data_room=index,
                    data_kind=kind, data_precision=mark['precision'])
        rules = room_rules.get(index, ())
        if kind == 'tile':
            tile = mark['tile']
            g.set('data-tile', str(tile))
            glyph = str(tile)
            title = f'板块 {tile}'
            if rules:
                title += ' · ' + '、'.join(RULE_NAMES[rule] for rule in RULE_NAMES if rule in rules)
            body, border = ('#48124e', '#ff83ee') if rules else ('#18243a', '#d5e7fa')
        else:
            glyph, title, body, border = roles[kind]
            title += '（房间级，具体点位未核验）'
        element(g, 'title', title)
        if rules:
            element(g, 'circle', r=8, fill='none', stroke='#ff83ee', stroke_width=1.6,
                    **{'class': 'marker-pulse', 'data_motion': 'pulse', 'opacity': 0})
        element(g, 'circle', r=8, fill=body, stroke='#180c24', stroke_width=2.8)
        element(g, 'circle', r=7.4, fill='none', stroke=border, stroke_width=1.6)
        if rules:
            element(g, 'circle', r=5.5, fill='none', stroke=border, stroke_width=.7)
        element(g, 'text', glyph, x=0, y=0, fill='#ffffff', font_size=8, font_weight=800,
                text_anchor='middle', dominant_baseline='central')


def band_color(t):
    rgb = hls_to_rgb((220 - 200*t)/360, .53 + .20*t, .74)
    return '#' + ''.join(f'{round(c*255):02x}' for c in rgb)


def build(projection, seams, *, navigation_supplement=False, layout=None):
    previous = layer_view(projection, seams, layout=layout)
    original = ET.fromstring(previous[previous.index('<svg viewBox='):previous.index('</svg>')+6])
    bands = sorted(((int(g.get('data-layer')), g) for g in original.findall('g')
                    if g.get('data-layer') not in (None, 'all')), key=lambda item:item[0])
    if not bands:
        raise ValueError('Expected height bands')
    width = 1000
    map_top, map_height = 88, 690
    legend_y = map_top + map_height + 24
    height = legend_y + 124
    low, high = bands[0][0], bands[-1][0]
    level_names = ('low', 'mid', 'high')

    def level_for(band):
        return 'mid' if low == high else level_names[min(2, (3 * (band - low)) // (high - low))]
    svg = ET.Element('svg', {'xmlns':'http://www.w3.org/2000/svg','id':'share-map',
                             'viewBox':f'0 0 {width} {height}', 'role':'img',
                             'aria-labelledby':'map-title map-desc', 'font-family':'system-ui, Microsoft YaHei, sans-serif'})
    landmarks = layout.get('room_landmarks') if layout is not None else None
    is_ur = layout is not None and layout.get('node') == 'ClanNode16' and layout.get('arbitration') is True
    name = 'Ur 仲裁' if is_ur else 'Kappa'
    legend_caption = ('1 / 7 / 8：板块　生 / 撤：出生房 / 撤离房（非确切点）'
                      '　' + ('' if is_ur else '双环：规则命中　') + '空心点：接缝采样')
    if landmarks is not None:
        svg.set('data-landmark-evidence', 'room_identity_v1')
    element(svg,'title',f'{name} 全图与高度图例',id='map-title')
    description = ('碰撞面候选俯视图，非可通行图。' + legend_caption + '。图例从高到低。'
                   if landmarks is not None else '碰撞面候选俯视图。紫色圆标标注命中板块；图例从高到低。')
    element(svg,'desc',description,id='map-desc')
    element(svg,'rect',width=width,height=height,fill='#111b2b')
    element(svg,'text',f'{name.upper()} / 全局地形候选',x=26,y=37,fill='#edf3ff',font_size=27,font_weight=700)
    element(svg,'text','X/Z 俯视 · 相对高度 · 研究预览，非可通行图',x=26,y=66,fill='#b9c9dd',font_size=17)
    element(svg,'rect',x=18,y=map_top,width=964,height=map_height,rx=10,fill='#0e1624',stroke='#40546d')
    inner = element(svg,'svg',x=25,y=map_top+7,width=950,height=map_height-14,viewBox=original.get('viewBox'))
    scale = element(element(svg,'defs'),'linearGradient',id='height-scale',x1='0%',y1='0%',x2='100%',y2='0%')
    for i in range(65):
        element(scale,'stop',offset=f'{100*i/64:g}%',stop_color=band_color(1-i/64))
    for band, group in bands:
        color = band_color((band-low)/(high-low) if high != low else .5)
        g = element(inner,'g',data_band=band,data_level=level_for(band))
        for p in group.findall('path'):
            element(g,'path',d=p.get('d'),fill=color,data_room=p.get('data-room'))
    pairs = {frozenset(rule['rooms']) for rule in layout['matches']} if landmarks is not None and not is_ur else set()
    marked_seams = {str(edge['child']) for edge in seams['seams']
                    if frozenset((edge['parent'], edge['child'])) in pairs}
    for old in original.find("g[@id='seam-markers']"):
        pin = element(inner,'circle',cx=old.get('cx'),cy=old.get('cy'),r=1.7,fill='#0e1624',stroke='#c2d8f0',stroke_width=.65)
        if old.get('data-seam') in marked_seams:
            pin.set('data-matched-seam', '1')
    active_rules = set()
    if landmarks is not None:
        draw_room_markers(inner, projection['rooms'], landmarks, layout['matches'])
    else:
        # Keep historical fixture exports compatible; they predate the room identity payload.
        for old in original.find("g[@id='highlights']"):
            rules = old.get('data-rules').split()
            active_rules.update(rules)
            names = '、'.join(RULE_NAMES[r] for r in RULE_NAMES if r in rules)
            index = int(old.get('data-highlight'))
            room = projection['rooms'][index]
            x, z = interior_anchor(room['spans'])
            tile = {'GrnIntermediateOne': '1', 'GrnIntermediateSeven': '7', 'GrnIntermediateEight': '8'}[room['asset']]
            g = element(inner,'g',transform=f'translate({x} {z})',data_highlight=index,data_tile=tile)
            element(g,'title',f'{names} · 板块 {tile}')
            element(g,'circle',r=8,fill='none',stroke='#ff83ee',stroke_width=1.6,**{'class':'marker-pulse','data_motion':'pulse','opacity':0})
            element(g,'circle',r=8,fill='#48124e',stroke='#180c24',stroke_width=2.8)
            element(g,'circle',r=7.4,fill='none',stroke='#ff83ee',stroke_width=1.6)
            element(g,'text',tile,x=0,y=0,fill='#fff',font_size=9,font_weight=800,text_anchor='middle',dominant_baseline='central')
    element(svg,'text','相对高度',x=26,y=legend_y+18,fill='#edf3ff',font_size=26,font_weight=700)
    element(svg,'rect',x=26,y=legend_y+31,width=948,height=18,rx=7,
            fill='url(#height-scale)' if low != high else band_color(.5))
    for label, x, anchor in (('高',26,'start'),('中',500,'middle'),('低',974,'end')):
        element(svg,'text',label,x=x,y=legend_y+79,fill='#edf3ff',font_size=25,text_anchor=anchor)
    matched_names = '、'.join(RULE_NAMES[r] for r in RULE_NAMES if r in active_rules)
    marker_label = (legend_caption if landmarks is not None else
                    (f'紫色圆标：{matched_names} / ' if matched_names else '') + '空心点：接缝采样')
    element(svg,'text',marker_label,x=26,y=legend_y+110,fill='#b9c9dd',font_size=20)
    available = {level_for(band) for band, _ in bands}
    buttons = []
    for key, label in (('all','全图'),('high','高层'),('mid','中层'),('low','低层')):
        pressed = 'true' if key == 'all' else 'false'
        disabled = '' if key == 'all' or key in available else ' disabled'
        buttons.append(f'<button type="button" data-level="{key}" aria-pressed="{pressed}"{disabled}>{label}</button>')
    template = (PAGE.replace('Kappa', 'Ur 仲裁').replace('kappa-height-map.png', 'ur-height-map.png')
                if is_ur else PAGE)
    page = template.replace('@SVG@',ET.tostring(svg,encoding='unicode')).replace('@HEIGHT_BUTTONS@',''.join(buttons))
    if navigation_supplement:
        page = page.replace('碰撞轮廓尚未与游戏小地图逐项对照', '板块「1」的缺块依据导航三角面补绘，尚未与游戏小地图逐项对照')
        page = page.replace('相对高度 · 研究预览，非可通行图', '相对高度 · 板块 1 含导航候选 · 非可通行图')
        page = page.replace('碰撞面候选俯视图。', '碰撞面与局部导航面候选俯视图。')
    return page


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('projection','seams','output'):
        parser.add_argument(arg,type=Path)
    args=parser.parse_args()
    page=build(json.loads(args.projection.read_bytes()),json.loads(args.seams.read_bytes()))
    with args.output.open('x',encoding='utf-8',newline='\n') as out:
        out.write(page)
