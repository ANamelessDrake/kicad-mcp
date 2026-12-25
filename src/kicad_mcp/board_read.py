"""Read .kicad_pcb files: everything on a board, or the part a caller asks for."""

from __future__ import annotations

import dataclasses
import difflib
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from . import board_items as items
from . import geometry, validate
from .guard import BOARD
from .sexp_parser import SexpList, load_design
from .types import (
    BoardTextInfo,
    FootprintInstance,
    GraphicInfo,
    LayerInfo,
    NetInfo,
    PadInfo,
    PCBData,
    Point,
    TraceInfo,
    ViaInfo,
    ZoneInfo,
)

# ── Whole board ─────────────────────────────────────────────────────────────


def read_pcb(file_path: str) -> PCBData:
    """Read and parse a .kicad_pcb file into structured data."""
    return _read_tree(load_design(file_path, BOARD))


def _read_tree(root: SexpList) -> PCBData:
    nets = {
        int(node.children[1]): str(node.children[2])
        for node in root.find_all("net") if len(node.children) >= 3
    }
    copper = items.copper_layers(root)
    outline, cutouts, others = _sort_loops(geometry.edge_loops(root))
    data = PCBData(
        nets=[NetInfo(number, name) for number, name in nets.items()],
        zones=[_zone(node, copper) for node in root.find_all("zone")],
        board_outline=outline, board_cutouts=cutouts, other_outlines=others,
        layers=[LayerInfo(**entry) for entry in items.layer_table(root.find("layers"))],
        thickness=items.number(root.find("general"), "thickness"),
    )
    for node in root.children:
        if not isinstance(node, SexpList):
            continue
        if node.tag == "footprint" and len(node.children) >= 2:
            data.footprints.append(read_footprint(node))
        elif node.tag in ("segment", "arc"):
            data.traces.append(_trace(node, nets))
        elif node.tag == "via":
            data.vias.append(_via(node, nets, copper))
        elif node.tag in ("gr_text", "gr_text_box"):
            data.texts.append(_text(node))
        elif node.tag in ("dimension", "image", "target") or geometry.shape_name(node):
            data.graphics.append(_graphic(node))
    return data


def _point(value: items.XY | None) -> Point | None:
    return Point(*value) if value else None


def _position(node: SexpList, tag: str = "at") -> Point:
    return _point(items.xy(node.find(tag))) or Point(0.0, 0.0)


def _points(values: Iterable[items.XY]) -> list[Point]:
    return [Point(*value) for value in values]


def _net_number(node: SexpList) -> int:
    return int(items.number(node, "net") or 0)


def read_footprint(node: SexpList) -> FootprintInstance:
    at = node.find("at")
    position, rotation = _position(node), items.at_angle(at)
    attributes = items.words(node.find("attr"))
    return FootprintInstance(
        uuid=items.item_uuid(node), footprint_lib=str(node.children[1]),
        reference=items.reference(node), value=items.footprint_value(node),
        position=position, rotation=rotation, layer=items.value(node, "layer", "F.Cu"),
        pads=[_pad(pad, position, rotation) for pad in node.find_all("pad")
              if len(pad.children) >= 2],
        attributes=attributes, dnp="dnp" in attributes, locked=items.flag(node, "locked"),
    )


def _pad(node: SexpList, origin: Point, rotation: float) -> PadInfo:
    net, position = node.find("net"), _position(node)
    kind, shape = (items.words(node) + ["", ""])[1:3]
    size, drill = node.find("size"), node.find("drill")
    return PadInfo(
        number=str(node.children[1]), net_number=_net_number(node),
        net_name=str(net.children[2]) if net and len(net.children) >= 3 else "",
        position=position,
        absolute_position=Point(
            *geometry.to_board(origin.x, origin.y, rotation, position.x, position.y)
        ),
        type=kind, shape=shape, size=_numbers(size), rotation=items.at_angle(node.find("at")),
        drill=_numbers(drill), layers=items.words(node.find("layers")),
    )


def _numbers(node: SexpList | None) -> list[float] | None:
    found = [float(c) for c in node.children[1:] if isinstance(c, (int, float))] if node else []
    return found or None


def _trace(node: SexpList, nets: dict[int, str]) -> TraceInfo:
    net, width = _net_number(node), items.number(node, "width")
    return TraceInfo(
        uuid=items.item_uuid(node), start=_position(node, "start"), end=_position(node, "end"),
        mid=_point(items.xy(node.find("mid"))) if node.tag == "arc" else None,
        width=0.25 if width is None else width, layer=items.value(node, "layer", "F.Cu"),
        net=net, net_name=nets.get(net, ""), locked=items.flag(node, "locked"),
    )


def _via(node: SexpList, nets: dict[int, str], copper: list[str]) -> ViaInfo:
    net, layers = _net_number(node), items.item_layers(node, copper)
    size, drill = items.number(node, "size"), items.number(node, "drill")
    return ViaInfo(
        uuid=items.item_uuid(node), position=_position(node),
        size=0.8 if size is None else size, drill=0.4 if drill is None else drill,
        net=net, net_name=nets.get(net, ""), type=_via_type(node, layers), layers=layers,
        locked=items.flag(node, "locked"),
    )


def _via_type(node: SexpList, layers: list[str]) -> str:
    kinds = items.words(node)
    if "micro" in kinds:
        return "micro"
    if "blind" in kinds:  # KiCad's word for both kinds
        return "blind" if {"F.Cu", "B.Cu"} & set(layers) else "buried"
    return "through"


_PAD_CONNECTIONS = {"yes": "solid", "no": "none", "thru_hole_only": "thru_hole_only"}


def _zone(node: SexpList, copper: list[str]) -> ZoneInfo:
    outline, *holes = [geometry.point_list(p) for p in node.find_all("polygon")] or [[]]
    layers = items.item_layers(node, copper)
    connect, fill, keepout = node.find("connect_pads"), node.find("fill"), node.find("keepout")
    info = ZoneInfo(
        uuid=items.item_uuid(node), net_number=_net_number(node),
        net_name=items.value(node, "net_name"), layer=layers[0] if layers else "",
        layers=layers, outline=_points(outline), holes=[_points(hole) for hole in holes],
        name=items.value(node, "name"), priority=int(items.number(node, "priority") or 0),
        locked=items.flag(node, "locked"),
    )
    if keepout is not None:
        info.not_allowed = [
            str(rule.tag) for rule in keepout.children
            if isinstance(rule, SexpList) and "not_allowed" in items.words(rule)
        ]
        return info
    info.clearance = items.number(connect, "clearance")
    info.min_thickness = items.number(node, "min_thickness")
    info.pad_connection = next(
        (_PAD_CONNECTIONS[w] for w in items.words(connect) if w in _PAD_CONNECTIONS), "thermal")
    info.thermal_gap = items.number(fill, "thermal_gap")
    info.thermal_bridge_width = items.number(fill, "thermal_bridge_width")
    info.fill_type = "hatch" if fill and items.value(fill, "mode") == "hatch" else "solid"
    info.filled = node.find("filled_polygon") is not None
    return info


def _text(node: SexpList) -> BoardTextInfo:
    effects = node.find("effects")
    font = effects.find("font") if effects else None
    at = node.find("at") or node.find("start")  # a text box has a rectangle instead
    return BoardTextInfo(
        uuid=items.item_uuid(node), text=(items.words(node) or [""])[0],
        position=_point(items.xy(at)) or Point(0.0, 0.0), rotation=items.at_angle(node.find("at")),
        layer=items.value(node, "layer"), size=_numbers(font.find("size")) if font else None,
        thickness=items.number(font, "thickness"),
        justify=items.words(effects.find("justify")) if effects else [],
        locked=items.flag(node, "locked"),
    )


def _graphic(node: SexpList) -> GraphicInfo:
    shape = geometry.shape_name(node) or str(node.tag)
    info = GraphicInfo(
        uuid=items.item_uuid(node), shape=shape, layer=items.value(node, "layer"),
        width=items.stroke_width(node),
        filled=(items.words(node.find("fill")) or ["none"])[0] not in ("none", "no"),
        locked=items.flag(node, "locked"),
    )
    if shape == "circle":
        info.center, edge = _position(node, "center"), _position(node, "end")
        info.radius = round(math.dist(dataclasses.astuple(info.center),
                                      dataclasses.astuple(edge)), 6)
    elif shape == "arc" and (ends := geometry.arc_ends(node)):
        info.start, info.mid, info.end = _points(ends)
    elif shape in ("line", "rect"):
        info.start, info.end = _position(node, "start"), _position(node, "end")
    elif shape in ("polygon", "curve", "dimension"):
        info.points = _points(geometry.point_list(node))
    else:
        info.start = _position(node)
    return info


def _sort_loops(
    loops: list[list[items.XY]],
) -> tuple[list[Point], list[list[Point]], list[list[Point]]]:
    """Split the loops on Edge.Cuts into the outline, its cutouts and everything else."""
    if not loops:
        return [], [], []
    outline, *rest = loops
    cutouts = [lp for lp in rest if len(lp) >= 3 and geometry.contains(outline, _inner_point(lp))]
    others = [lp for lp in rest if not any(lp is c for c in cutouts)]
    return _points(outline), [_points(lp) for lp in cutouts], [_points(lp) for lp in others]


def _inner_point(loop: list[items.XY]) -> items.XY:
    """Return a point just inside a loop, so that loops which touch are told apart."""
    (x1, y1), (x2, y2) = loop[0], loop[1]
    length = math.dist(loop[0], loop[1]) or 1.0
    x, y = (x1 + x2) / 2, (y1 + y2) / 2
    dx, dy = (y1 - y2) / length * 1e-3, (x2 - x1) / length * 1e-3
    return (x + dx, y + dy) if geometry.contains(loop, (x + dx, y + dy)) else (x - dx, y - dy)


# ── Selected parts ──────────────────────────────────────────────────────────

DEFAULT_SECTIONS = (
    "nets", "footprints", "traces", "vias", "zones",
    "board_outline", "board_cutouts", "other_outlines",
)
SECTIONS = (*DEFAULT_SECTIONS, "texts", "graphics", "layers")

_MAX_POINTS = 60


def read_board(
    file_path: str,
    sections: Sequence[str] | None = None,
    region: Sequence[float] | None = None,
    layer: str | None = None,
    net: str | None = None,
    refs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read the requested sections of a board, keeping only items that match every filter.

    sections defaults to DEFAULT_SECTIONS, or to what the filters can select
    when net or refs is given. Returns the sections plus "counts", the number
    of items in each section of the whole board.
    """
    if refs is not None and isinstance(refs, str):
        raise ValueError(f"refs must be a list of references, not {refs!r}.")
    wanted = _wanted_sections(sections, net, refs)
    box = _region(region)
    data = read_pcb(file_path)
    layer = _known_layer(data, layer)
    if net is not None:
        require_known(net, [n.name for n in data.nets], "net")

    result: dict[str, Any] = {"thickness": data.thickness}
    for section in wanted:
        found = getattr(data, section)
        keep = _FILTERS.get(section)
        if keep:
            found = [item for item in found if keep(item, box, layer, net, refs)]
        result[section] = [plain(item) for item in found]
    if refs is not None:
        known = {fp.reference for fp in data.footprints}
        result["refs_not_found"] = [ref for ref in refs if ref not in known]
    result["counts"] = {name: len(getattr(data, name)) for name in SECTIONS}
    return result


def list_footprints(
    file_path: str,
    region: Sequence[float] | None = None,
    layer: str | None = None,
    net: str | None = None,
    refs: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return one short entry per footprint that matches every filter."""
    box = _region(region)
    data = read_pcb(file_path)
    layer = _known_layer(data, layer)
    if net is not None:
        require_known(net, [n.name for n in data.nets], "net")
    uses = Counter(fp.reference for fp in data.footprints)
    result = []
    for fp in sorted(data.footprints, key=lambda fp: _natural(fp.reference)):
        if not _keep_footprint(fp, box, layer, net, refs):
            continue
        entry: dict[str, Any] = {
            "ref": fp.reference, "value": fp.value, "lib": fp.footprint_lib,
            "x": fp.position.x, "y": fp.position.y, "rotation": fp.rotation,
            "layer": fp.layer, "pads": len(fp.pads),
        }
        entry.update({flag: True for flag in ("dnp", "locked") if getattr(fp, flag)})
        if uses[fp.reference] > 1:
            entry["uuid"] = fp.uuid
        result.append(entry)
    return result


def _natural(text: str) -> list[tuple[int, int, str]]:
    """Sort key that puts R2 before R10."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in re.split(r"([0-9]+)", text) if part]


def list_nets(file_path: str, query: str | None = None) -> list[dict[str, Any]]:
    """Return every named net with its number of pads, traces, vias and zones."""
    data = read_pcb(file_path)
    pads = Counter(pad.net_name for fp in data.footprints for pad in fp.pads)
    traces, vias, zones = (
        Counter(item.net_name for item in found) for found in (data.traces, data.vias, data.zones)
    )
    return [
        {"name": net.name, "pads": pads[net.name], "traces": traces[net.name],
         "vias": vias[net.name], "zones": zones[net.name]}
        for net in sorted(data.nets, key=lambda net: _natural(net.name))
        if net.name and (query is None or query.lower() in net.name.lower())
    ]


def _wanted_sections(
    sections: Sequence[str] | None, net: str | None, refs: Sequence[str] | None
) -> list[str]:
    if sections is None:
        if refs is not None:
            return ["footprints"]
        if net is not None:
            return ["nets", "footprints", "traces", "vias", "zones"]
        return list(DEFAULT_SECTIONS)
    if isinstance(sections, str):
        sections = [sections]
    unknown = [s for s in sections if s not in SECTIONS]
    if unknown:
        raise ValueError(f"Unknown sections {unknown}. Choose from {', '.join(SECTIONS)}.")
    return list(dict.fromkeys(sections))


def _region(region: Sequence[float] | None) -> tuple[float, float, float, float] | None:
    if region is None:
        return None
    if isinstance(region, str) or len(region) != 4:
        raise ValueError(f"region must be [x1, y1, x2, y2] in mm, not {region!r}.")
    x1, y1, x2, y2 = (validate.coordinate(v, "region") for v in region)
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _known_layer(data: PCBData, layer: str | None) -> str | None:
    if layer is None:
        return None
    enabled = {info.name: info.user_name or info.name for info in data.layers}
    return items.match_layers(enabled, [layer])[0]


def require_known(name: str, known: list[str], what: str) -> None:
    if name not in known:
        close = difflib.get_close_matches(name, known, n=5, cutoff=0.4)
        close = close or [k for k in known if name.lower() in k.lower()][:5]
        hint = f" Similar: {', '.join(close)}." if close else ""
        raise ValueError(f"This board has no {what} {name!r}.{hint}")


Box = tuple[float, float, float, float]


def _overlaps(points: Iterable[Point | None], box: Box | None, margin: float = 0.0) -> bool:
    """Tell whether the bounding box of points, grown by margin, reaches into box."""
    if box is None:
        return True
    known = [p for p in points if p]
    if not known:
        return False
    return (min(p.x for p in known) - margin <= box[2]
            and max(p.x for p in known) + margin >= box[0]
            and min(p.y for p in known) - margin <= box[3]
            and max(p.y for p in known) + margin >= box[1])


def _keep_footprint(
    fp: FootprintInstance, box: Box | None, layer: str | None, net: str | None,
    refs: Sequence[str] | None,
) -> bool:
    spots = [fp.position, *(pad.absolute_position for pad in fp.pads)]
    return (
        any(_overlaps([p], box) for p in spots)
        and layer in (None, fp.layer)
        and (net is None or any(pad.net_name == net for pad in fp.pads))
        and (refs is None or fp.reference in refs)
    )


def _depth(copper_layer: str) -> int:
    return {"F.Cu": 0, "B.Cu": 99}.get(copper_layer) or int(copper_layer.strip("FInBCu.") or 0)


def _via_reaches(via: ViaInfo, layer: str) -> bool:
    ends = [_depth(name) for name in via.layers]
    return layer.endswith(".Cu") and bool(ends) and min(ends) <= _depth(layer) <= max(ends)


def _graphic_points(g: GraphicInfo) -> list[Point | None]:
    if g.center and g.radius is not None:
        return [Point(g.center.x - g.radius, g.center.y - g.radius),
                Point(g.center.x + g.radius, g.center.y + g.radius)]
    return [g.start, g.mid, g.end, *(g.points or [])]


_FILTERS: dict[str, Callable[..., bool]] = {
    "nets": lambda n, box, layer, net, refs: net in (None, n.name),
    "footprints": _keep_footprint,
    "traces": lambda t, box, layer, net, refs: (
        _overlaps([t.start, t.mid, t.end], box, t.width / 2)
        and layer in (None, t.layer) and net in (None, t.net_name)),
    "vias": lambda v, box, layer, net, refs: (
        _overlaps([v.position], box, v.size / 2)
        and (layer is None or _via_reaches(v, layer)) and net in (None, v.net_name)),
    "zones": lambda z, box, layer, net, refs: (
        _overlaps(z.outline, box) and (layer is None or layer in z.layers)
        and net in (None, z.net_name)),
    "texts": lambda t, box, layer, net, refs: (
        _overlaps([t.position], box) and layer in (None, t.layer)),
    "graphics": lambda g, box, layer, net, refs: (
        _overlaps(_graphic_points(g), box) and layer in (None, g.layer)),
}

# Left out of the output while they hold nothing worth stating
_OPTIONAL = frozenset({"attributes", "holes", "name", "justify", "user_name"})


def plain(item: Any) -> Any:
    """Convert a dataclass to plain values, without unset fields and false flags."""
    if isinstance(item, list):
        return [plain(value) for value in item]
    if not dataclasses.is_dataclass(item):
        return item
    result = {}
    for f in dataclasses.fields(item):
        value = getattr(item, f.name)
        if value is None or value is False or (f.name in _OPTIONAL and not value):
            continue
        if f.name == "points" and len(value) > _MAX_POINTS:
            result["point_count"] = len(value)
            result["bounding_box"] = [
                min(p.x for p in value), min(p.y for p in value),
                max(p.x for p in value), max(p.y for p in value),
            ]
            continue
        result[f.name] = plain(value)
    return result
