"""Extract the three workbench map templates into versioned, offline WPF data."""

import argparse
import json
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET


DESKTOP = Path(__file__).resolve().parent
SOURCE = DESKTOP.parent / "artifacts" / "WF-CSC-Roll-dual-workbench.html"
SAMPLES = ("kappa17", "kappa78", "ur")
LEVELS = {"high", "mid", "low"}
NS = "{http://www.w3.org/2000/svg}"
NUMBER = r"-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
# These terrain paths consist of closed, axis-aligned runs. Validate the
# grammar rather than passing through arbitrary SVG markup or path commands.
TERRAIN = re.compile(rf"(?:M{NUMBER},{NUMBER}h{NUMBER}v{NUMBER}H{NUMBER}Z)+")
OLD_NAME, NEW_NAME = "【Kappa：7+8】", "【Kappa：任意78】"


def expect(condition, message):
    if not condition:
        raise ValueError(message)


def kind(node):
    expect(node.tag.startswith(NS), f"非 SVG 元素：{node.tag}")
    return node.tag.removeprefix(NS)


def attrs(node, allowed):
    unexpected = node.attrib.keys() - set(allowed.split())
    expect(not unexpected, f"{kind(node)} 含有未支持的属性：{sorted(unexpected)}")


def number(raw):
    expect(re.fullmatch(NUMBER, raw), f"不支持的数值：{raw}")
    value = float(raw)
    expect(math.isfinite(value), f"非有限数值：{raw}")
    return int(value) if value.is_integer() else value


def n(node, key, default=None):
    return number(node.attrib[key] if default is None else node.get(key, default))


def color(raw):
    if raw == "none":
        return None
    expect(re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", raw), f"不支持的颜色：{raw}")
    return raw.lower()


def viewbox(node):
    values = [number(item) for item in node.attrib["viewBox"].split()]
    expect(len(values) == 4 and min(values[2:]) > 0, "viewBox 必须包含坐标及正尺寸")
    return values


def rect(node):
    return [n(node, key, default) for key, default in
            (("x", "0"), ("y", "0"), ("width", None), ("height", None))]


def circle(node, extra=""):
    attrs(node, f"cx cy r fill stroke stroke-width {extra}")
    return {"at": [n(node, "cx", "0"), n(node, "cy", "0")], "radius": n(node, "r"),
            "fill": color(node.attrib["fill"]), "stroke": color(node.get("stroke", "none")),
            "strokeWidth": n(node, "stroke-width", "1")}


def text(node):
    attrs(node, "x y fill font-size font-weight text-anchor dominant-baseline")
    anchor = node.get("text-anchor", "start")
    baseline = node.get("dominant-baseline", "alphabetic")
    expect(not len(node) and node.text and anchor in {"start", "middle", "end"}
           and baseline in {"alphabetic", "central"}, "不支持的 SVG 文案或对齐")
    return {"value": node.text.replace(OLD_NAME, NEW_NAME), "at": [n(node, "x"), n(node, "y")],
            "size": n(node, "font-size"), "weight": n(node, "font-weight", "400"),
            "fill": color(node.attrib["fill"]), "anchor": anchor, "baseline": baseline}


def band(node):
    attrs(node, "data-band data-level")
    level = node.attrib["data-level"]
    expect(level in LEVELS, f"未知高度层：{level}")
    paths = []
    for path in node:
        expect(kind(path) == "path" and not len(path), "高度组仅支持地形路径")
        attrs(path, "d fill data-room")
        d = path.attrib["d"]
        expect(TERRAIN.fullmatch(d), "地形路径不是已支持的闭合矩形段")
        paths.append({"d": d, "fill": color(path.attrib["fill"]), "room": n(path, "data-room")})
    expect(paths, "空高度组")
    return {"height": n(node, "data-band"), "level": level, "paths": paths}


def marker_position(node):
    match = re.fullmatch(rf"translate\(({NUMBER}) ({NUMBER})\)", node.attrib["transform"])
    expect(match, "标记只支持 SVG translate(x y)")
    return list(map(number, match.groups()))


def check_pulse(node):
    expect(node.get("data-motion") == "pulse" and node.get("opacity") == "0", "脉冲初态必须不可见")


def marker(node):
    attrs(node, "transform data-highlight data-tile")
    expect([kind(child) for child in node] == ["title", "circle", "circle", "circle", "text"],
           "标记结构与模板约定不符")
    title, pulse, body, ring, label = node
    check_pulse(pulse)
    return {"at": marker_position(node), "tile": n(node, "data-tile"), "hit": n(node, "data-highlight"),
            "title": (title.text or "").replace(OLD_NAME, NEW_NAME),
            "circles": [circle(body), circle(ring)], "label": text(label)}


def room_marker(node):
    attrs(node, "transform data-room data-kind data-precision data-tile")
    role = node.attrib["data-kind"]
    expect(role in {"tile", "spawn", "extraction"} and node.attrib["data-precision"] == "room",
           "未知的房间标记类型或精度")
    room = n(node, "data-room")
    expect(type(room) is int and room >= 0, "无效的房间标记索引")
    children = [kind(child) for child in node]
    matched = children == ["title", "circle", "circle", "circle", "circle", "text"]
    expect((matched and role == "tile") or children == ["title", "circle", "circle", "text"],
           "房间标记形状不符")
    if matched:
        check_pulse(node[1])
    data = {"at": marker_position(node), "room": room, "kind": role, "precision": "room",
            "title": node[0].text, "matched": matched,
            "circles": [circle(shape) for shape in node[2 if matched else 1:-1]], "label": text(node[-1])}
    if role == "tile":
        data["tile"] = n(node, "data-tile")
        expect(data["tile"] in {1, 4, 7, 8} and str(data["tile"]) == data["label"]["value"], "无效的板块编号")
    else:
        expect("data-tile" not in node.attrib, "出生房或撤离房不应包含板块编号")
    return data


def stops(defs):
    expect([kind(child) for child in defs] == ["linearGradient"], "未知图例渐变")
    gradient = defs[0]
    expect(gradient.attrib == {"id": "height-scale", "x1": "0%", "y1": "0%", "x2": "100%", "y2": "0%"},
           "色带必须是水平渐变")
    result = []
    for stop in gradient:
        expect(kind(stop) == "stop", "渐变中发现非色标元素")
        attrs(stop, "offset stop-color")
        offset = stop.attrib["offset"]
        expect(offset.endswith("%"), "色标必须以百分比表示")
        result.append([number(offset[:-1]) / 100, color(stop.attrib["stop-color"])])
    positions = [offset for offset, _ in result]
    expect(positions and positions[0] == 0 and positions[-1] == 1 and positions == sorted(positions),
           "色带必须按顺序覆盖 0% 至 100%")
    return result


def extract(sample, template):
    start = re.search(r"<svg(?=\s)", template)
    end = template.rfind("</svg>")
    expect(start and end >= start.end(), "缺少地图 SVG")
    root = ET.fromstring(template[start.start():end + len("</svg>")])
    expect(kind(root) == "svg" and root.get("id") == "share-map", "模板中未定位到 share-map")
    attrs(root, "id viewBox role aria-labelledby font-family data-landmark-evidence")
    evidence = root.get("data-landmark-evidence")
    expect(evidence in (None, "room_identity_v1"), "未知的地图标记证据版本")
    expect([kind(child) for child in root] ==
           "title desc rect text text rect svg defs text rect text text text text".split(), "地图海报结构变化")
    title, desc, background, heading, subtitle, frame, inner, defs, *legend = root
    attrs(background, "x y width height fill")
    attrs(frame, "x y width height rx stroke fill")
    attrs(inner, "x y width height viewBox")
    for shape in (background, frame, inner, legend[1]):
        expect(min(rect(shape)[2:]) > 0, "地图矩形的尺寸必须为正")
    expect(rect(background) == viewbox(root), "背景尺寸与海报 viewBox 不同")
    attrs(legend[1], "x y width height rx fill")
    legend_fill = legend[1].attrib["fill"]
    gradient_stops = stops(defs)
    if legend_fill != "url(#height-scale)":
        expect(sample == "live", "图例未引用高度色带")
        # Share maps with only one height render a solid color, while WPF
        # represents the legend as a brush with at least two gradient stops.
        solid = color(legend_fill)
        expect(solid is not None, "高度色带颜色不能为空")
        gradient_stops = [[0, solid], [1, solid]]
    bands, seams, markers = [], [], []
    for child in inner:
        tag = kind(child)
        if tag == "g" and "data-band" in child.attrib:
            expect(not seams and not markers, "地形应绘制在接缝和标记下方")
            bands.append(band(child))
        elif tag == "circle":
            expect(not markers, "接缝应绘制在标记下方")
            seam = circle(child, "data-matched-seam")
            if "data-matched-seam" in child.attrib:
                expect(sample == "live" and child.get("data-matched-seam") == "1", "无效的接缝命中标记")
                seam["matched"] = True
            seams.append(seam)
        elif tag == "g" and evidence is not None:
            markers.append(room_marker(child))
        elif tag == "g" and "data-highlight" in child.attrib:
            markers.append(marker(child))
        else:
            raise ValueError(f"未支持的地图元素：{tag}")
    if sample == "live":
        expect(bands, "地图缺少地形高度层")
    else:
        expect({layer["level"] for layer in bands} == LEVELS and seams, "地图缺少高度层或接缝")

    title_value = (title.text or "").replace(OLD_NAME, NEW_NAME)
    description = (desc.text or "").replace(OLD_NAME, NEW_NAME)
    header = text(heading)
    if sample == "kappa78":
        title_value = f"{NEW_NAME} 全图与高度图例"
        description = description.replace("标注命中板块", f"标注{NEW_NAME}命中板块")
        header["value"] = f"{NEW_NAME} / 全局地形候选"
    scene = {
        "version": 1, "sample": sample, "title": title_value, "description": description,
        "poster": viewbox(root), "background": color(background.attrib["fill"]),
        "headings": [header, text(subtitle)],
        "frame": {"rect": rect(frame), "radius": n(frame, "rx"),
                  "fill": color(frame.attrib["fill"]), "stroke": color(frame.attrib["stroke"])},
        "viewport": rect(inner), "viewBox": viewbox(inner), "bands": bands,
        "seams": seams, "markers": markers,
        "legend": {"rect": rect(legend[1]), "radius": n(legend[1], "rx"),
                   "stops": gradient_stops, "labels": [text(label) for label in (legend[0], *legend[2:])]},
    }
    if evidence is not None:
        scene["landmarkEvidence"] = evidence
    return scene


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify checked-in maps without writing")
    args = parser.parse_args()
    html = SOURCE.read_text(encoding="utf-8")
    outputs = {}
    for sample in SAMPLES:
        templates = re.findall(rf'<template id="sample-{sample}">(.*?)</template>', html, re.S)
        try:
            expect(len(templates) == 1, "必须匹配唯一模板")
            data = extract(sample, templates[0])
            outputs[sample] = (json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        except (ValueError, KeyError, ET.ParseError) as error:
            parser.exit(1, f"{sample}: {error}\n")
    target = DESKTOP / "maps"
    if not args.check:
        target.mkdir(exist_ok=True)
    for sample, payload in outputs.items():
        path = target / f"{sample}.json"
        if args.check:
            if not path.is_file() or path.read_bytes() != payload:
                parser.exit(1, f"地图数据缺失或需要重新生成：{path.name}\n")
        else:
            path.write_bytes(payload)
        print(f"{path.name}: {len(payload):,} bytes")


if __name__ == "__main__":
    main()
