"""Edit zones, texts, drawings and part flags, and many tracks, vias or parts at once.

Each function reads and writes the board once, and changes nothing if any of
what it is given is wrong.
"""

from __future__ import annotations

import copy
import math
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import board_items as items
from . import board_outline, board_queries, cli, geometry, pcb, project, validate
from .guard import BOARD, edits
from .sexp_parser import (
    QuotedString,
    SexpList,
    escape_sexp_string as esc,
    load_design,
    parse,
    write_file,
)

Points = Sequence[Sequence[float]]

_DRC_LIMIT = 199  # violations of one kind that KiCad reports at most
_MAX_DRC_ROUNDS = 12


# ── Many items in one go ────────────────────────────────────────────────────


@edits(BOARD)
def add_traces(file_path: str, traces: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """Add several tracks. Returns the UUIDs of each one's segments."""
    entries = validate.entries(traces, "trace", {"net_name", "layer", "width", "points"})
    root = load_design(file_path, BOARD)
    result = []
    for i, entry in enumerate(entries):
        with validate.numbered("trace", i):
            net, layer, width, points = (validate.field(entry, key, "It")
                                         for key in ("net_name", "layer", "width", "points"))
            points = validate.points(points, 2, "A trace")
            if len(set(points)) < 2:
                raise ValueError("All trace segments were zero-length.")
            validate.size(width, "width")
            pcb._check_copper_layer(root, layer)
            pcb._ensure_net(root, net)  # a new net goes in before the tracks
            before = len(root.children)
            pcb._add_trace_to_root(root, net, layer, width, points)
            result.append([items.item_uuid(node) for node in root.children[before:]])
    write_file(file_path, root)
    return result


@edits(BOARD)
def add_vias(file_path: str, vias: Sequence[Mapping[str, Any]]) -> list[str]:
    """Add several vias. Returns their UUIDs."""
    entries = validate.entries(
        vias, "via", {"net_name", "x", "y", "size", "drill", "via_type", "layers"})
    root = load_design(file_path, BOARD)
    result = []
    for i, entry in enumerate(entries):
        with validate.numbered("via", i):
            x, y = (validate.coordinate(validate.field(entry, k, "It"), k) for k in ("x", "y"))
            size, drill = entry.get("size", 0.8), entry.get("drill", 0.4)
            validate.drilled(size, drill, "size")
            via_type = entry.get("via_type", "through")
            span = pcb._via_span(root, via_type, entry.get("layers"))
            result.append(pcb._add_via_to_root(
                root, validate.field(entry, "net_name", "It"), x, y, size, drill, via_type, span))
    write_file(file_path, root)
    return result


@edits(BOARD)
def move_footprints(file_path: str, moves: Sequence[Mapping[str, Any]]) -> int:
    """Move several footprints. Returns how many.

    Each move has a reference (or UUID) and any of x, y and rotation; what is
    left out stays as it is.
    """
    entries = validate.entries(moves, "move", {"reference", "x", "y", "rotation"})
    root = load_design(file_path, BOARD)
    seen: set[int] = set()
    for i, entry in enumerate(entries):
        with validate.numbered("move", i):
            fp = _footprint(root, validate.field(entry, "reference", "It"))
            if id(fp) in seen:
                raise ValueError(f"{entry['reference']!r} is moved twice.")
            seen.add(id(fp))
            if set(entry) == {"reference"}:
                raise ValueError("Give x, y or rotation.")
            old = items.xy(fp.find("at")) or (0.0, 0.0)
            pcb._move_node(fp, validate.coordinate(entry.get("x", old[0]), "x"),
                          validate.coordinate(entry.get("y", old[1]), "y"), entry.get("rotation"))
    write_file(file_path, root)
    return len(entries)


def _footprint(root: SexpList, reference: str) -> SexpList:
    fp = items.pick_footprint(root, reference)
    if fp is None:
        raise ValueError(f"No footprint {reference!r} on this board.")
    return fp


# ── Footprint flags ─────────────────────────────────────────────────────────

_ATTRIBUTES = {
    "dnp": "dnp", "exclude_from_bom": "exclude_from_bom",
    "exclude_from_position_files": "exclude_from_pos_files",
}
# The order KiCad writes them in
_ATTRIBUTE_ORDER = (
    "smd", "through_hole", "board_only", "exclude_from_pos_files", "exclude_from_bom",
    "allow_missing_courtyard", "dnp", "allow_soldermask_bridges",
)


@edits(BOARD)
def set_footprint_flags(
    file_path: str, references: Sequence[str], locked: bool | None = None,
    dnp: bool | None = None, exclude_from_bom: bool | None = None,
    exclude_from_position_files: bool | None = None,
) -> int:
    """Switch flags of some footprints on or off; None leaves one alone. Returns how many parts."""
    wanted = {"dnp": dnp, "exclude_from_bom": exclude_from_bom,
              "exclude_from_position_files": exclude_from_position_files}
    if isinstance(references, str) or not references:
        raise ValueError("references must be a list of at least one reference.")
    if locked is None and all(v is None for v in wanted.values()):
        raise ValueError("Give at least one flag to change.")
    root = load_design(file_path, BOARD)
    footprints = [_footprint(root, reference) for reference in references]
    for fp in footprints:
        if locked is not None:
            _set_locked(fp, locked)
        for name, on in wanted.items():
            if on is not None:
                _set_attribute(fp, _ATTRIBUTES[name], on)
    write_file(file_path, root)
    return len({id(fp) for fp in footprints})


def _set_locked(node: SexpList, locked: bool) -> None:
    if items.flag(node, "locked") == locked:
        return
    node.children = [
        c for c in node.children
        if not (c.tag == "locked" if isinstance(c, SexpList)
                else c == "locked" and not isinstance(c, QuotedString))
    ]
    if locked:
        first = next(i for i, c in enumerate(node.children) if isinstance(c, SexpList))
        node.children.insert(first, parse("(locked yes)"))


def _set_attribute(fp: SexpList, name: str, on: bool) -> None:
    attr = fp.find("attr")
    names = set(items.words(attr))
    if (name in names) == on:
        return
    names ^= {name}
    ordered = sorted(names, key=lambda n: _ATTRIBUTE_ORDER.index(n) if n in _ATTRIBUTE_ORDER
                     else len(_ATTRIBUTE_ORDER))
    if not ordered:
        fp.remove_child(attr)
    elif attr is not None:
        attr.children = ["attr", *ordered]
    else:
        last = max(i for i, c in enumerate(fp.children)
                   if isinstance(c, SexpList) and c.tag in ("layer", "at", "uuid", "property"))
        fp.children.insert(last + 1, SexpList(["attr", *ordered]))


# ── Zones ───────────────────────────────────────────────────────────────────

KEEPOUT_ITEMS = ("tracks", "vias", "pads", "copperpour", "footprints")


def _keepout(not_allowed: Sequence[str]) -> SexpList:
    if isinstance(not_allowed, str) or not not_allowed or set(not_allowed) - set(KEEPOUT_ITEMS):
        raise ValueError(
            f"not_allowed must list at least one of {', '.join(KEEPOUT_ITEMS)}, "
            f"not {not_allowed!r}.")
    return parse("(keepout " + " ".join(
        f"({name} {'not_allowed' if name in not_allowed else 'allowed'})" for name in KEEPOUT_ITEMS
    ) + ")")


@edits(BOARD)
def add_keepout(
    file_path: str, layers: str | Sequence[str], outline_points: Points,
    not_allowed: Sequence[str] = ("tracks", "vias", "copperpour"), name: str = "",
) -> str:
    """Add a rule area that keeps the named things out. Returns its UUID."""
    keepout = _keepout(not_allowed)
    points = validate.points(outline_points, 3, "A rule area")
    root = load_design(file_path, BOARD)
    zone_uuid = pcb._new_uuid()
    zone = parse(
        f'(zone (net 0) (net_name "") {pcb._zone_layers(root, layers)} (uuid "{zone_uuid}") '
        f'{_name_text(name)}(hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25) '
        f'(filled_areas_thickness no) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
        f'(polygon (pts {" ".join(f"(xy {x} {y})" for x, y in points)})))'
    )
    zone.children.insert(zone.children.index(zone.find("fill")), keepout)
    root.children.append(zone)
    write_file(file_path, root)
    return zone_uuid


def _name_text(name: str) -> str:
    return f'(name "{esc(name)}") ' if name else ""


# What a zone's settings may follow, in the order KiCad writes them
_ZONE_ORDER = (
    "net", "net_name", "locked", "layer", "layers", "uuid", "tstamp", "name", "hatch", "priority",
    "connect_pads", "min_thickness", "filled_areas_thickness", "keepout", "fill",
)


def _put(zone: SexpList, tag: str, node: SexpList | None) -> None:
    """Replace a zone's setting, or add it where KiCad would; None removes it."""
    old = zone.find(tag)
    if old is not None and node is not None:
        old.children = node.children
    elif old is not None:
        zone.remove_child(old)
    elif node is not None:
        before = _ZONE_ORDER[:_ZONE_ORDER.index(tag)]
        place = max((i for i, c in enumerate(zone.children)
                     if isinstance(c, SexpList) and c.tag in before), default=0)
        zone.children.insert(place + 1, node)


@edits(BOARD)
def update_zone(
    file_path: str, zone_uuid: str, *, name: str | None = None,
    layers: str | Sequence[str] | None = None, priority: int | None = None,
    clearance: float | None = None, min_thickness: float | None = None,
    pad_connection: str | None = None, thermal_gap: float | None = None,
    thermal_bridge_width: float | None = None, not_allowed: Sequence[str] | None = None,
    outline_points: Points | None = None, locked: bool | None = None,
) -> dict[str, Any] | None:
    """Change settings of a zone or rule area; None leaves one alone.

    Returns {needs_refill}, or None if there is no such zone.
    """
    copper_only = {
        "priority": priority, "clearance": clearance, "min_thickness": min_thickness,
        "pad_connection": pad_connection, "thermal_gap": thermal_gap,
        "thermal_bridge_width": thermal_bridge_width,
    }
    shape = {"layers": layers, "not_allowed": not_allowed, "outline_points": outline_points}
    if all(v is None for v in (*copper_only.values(), *shape.values(), name, locked)):
        raise ValueError("Give at least one setting to change.")
    root = load_design(file_path, BOARD)
    zone = items.pick_by_uuid(root.find_all("zone"), zone_uuid)
    if zone is None:
        return None
    rule_area = zone.find("keepout") is not None
    if rule_area and (given := [k for k, v in copper_only.items() if v is not None]):
        raise ValueError(f"Zone {zone_uuid} is a rule area, which has no {', '.join(given)}.")
    if not_allowed is not None:
        if not rule_area:
            raise ValueError(
                f"Zone {zone_uuid} is a copper zone; add a rule area with pcb_add_keepout.")
        _put(zone, "keepout", _keepout(not_allowed))

    if name is not None:
        _put(zone, "name", parse(_name_text(name)) if name else None)
    if locked is not None:
        _set_locked(zone, locked)
    if priority is not None:
        priority = validate.count(priority, "priority", minimum=0)
        _put(zone, "priority", parse(f"(priority {priority})") if priority else None)
    if min_thickness is not None:
        validate.size(min_thickness, "min_thickness")
        _put(zone, "min_thickness", parse(f"(min_thickness {min_thickness})"))
    if clearance is not None or pad_connection is not None:
        _set_pad_connection(zone, clearance, pad_connection)
    _set_thermals(zone, thermal_gap, thermal_bridge_width)
    if layers is not None:
        _set_zone_layers(root, zone, layers)
    if outline_points is not None:
        _set_zone_outline(zone, outline_points)
    write_file(file_path, root)
    changed = [*copper_only.values(), *shape.values()]
    return {"needs_refill": any(v is not None for v in changed)}


def _set_pad_connection(zone: SexpList, clearance: float | None, connection: str | None) -> None:
    old = zone.find("connect_pads")
    if clearance is None:
        clearance = items.number(old, "clearance") or 0
    validate.size(clearance, "clearance", allow_zero=True)
    if connection is None:
        word = " ".join(items.words(old))
    else:
        word = pcb.pad_connection_word(connection)
    _put(zone, "connect_pads", parse(f"(connect_pads {word} (clearance {clearance}))"))


def _set_thermals(zone: SexpList, gap: float | None, bridge: float | None) -> None:
    for tag, value in (("thermal_gap", gap), ("thermal_bridge_width", bridge)):
        if value is None:
            continue
        validate.size(value, tag)
        fill = zone.find("fill")
        if fill is None:
            fill = parse("(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5))")
            _put(zone, "fill", fill)
        if fill.find(tag) is not None:
            fill.find(tag).children = [tag, value]
        else:
            fill.append(SexpList([tag, value]))


def _set_zone_layers(root: SexpList, zone: SexpList, layers: str | Sequence[str]) -> None:
    node = parse(pcb._zone_layers(root, layers))
    old = zone.find("layers") or zone.find("layer")
    if old is None:
        _put(zone, str(node.tag), node)
    else:
        old.children = node.children
    kept = items.words(node)
    # Old copper would otherwise stay on layers the zone has left
    zone.children = [
        c for c in zone.children
        if not (isinstance(c, SexpList) and c.tag in ("filled_polygon", "fill_segments")
                and items.value(c, "layer", kept[0]) not in kept)
    ]


def _set_zone_outline(zone: SexpList, outline_points: Points) -> None:
    points = validate.points(outline_points, 3, "A zone outline")
    polygon = parse(f'(polygon (pts {" ".join(f"(xy {x} {y})" for x, y in points)}))')
    old = zone.find_all("polygon")
    place = zone.children.index(old[0]) if old else len(zone.children)
    zone.children = [c for c in zone.children if not any(c is o for o in old)]
    zone.children.insert(place, polygon)


# ── Texts and drawings ──────────────────────────────────────────────────────

_JUSTIFY = {"horizontal": ("left", "center", "right"), "vertical": ("top", "center", "bottom")}


@edits(BOARD)
def add_text(
    file_path: str, text: str, x: float, y: float, layer: str = "F.SilkS", size: float = 1.0,
    thickness: float | None = None, rotation: float = 0, horizontal: str = "center",
    vertical: str = "center", bold: bool = False, italic: bool = False,
    mirror: bool | None = None, knockout: bool = False,
) -> str:
    """Add a text. Returns its UUID.

    mirror defaults to on for back layers, so that the text reads correctly
    on the finished board.
    """
    if not text.strip():
        raise ValueError("text must not be empty.")
    x, y = validate.coordinate(x, "x"), validate.coordinate(y, "y")
    validate.size(size, "size")
    thickness = round(size * (0.2 if bold else 0.15), 4) if thickness is None else thickness
    if validate.size(thickness, "thickness") > size / 4:
        raise ValueError(f"thickness must be at most a quarter of size ({size / 4:g} mm).")
    angle = pcb._norm180(validate.number(rotation, "rotation"))
    for given, (axis, allowed) in zip((horizontal, vertical), _JUSTIFY.items()):
        if given not in allowed:
            raise ValueError(f"{axis} must be one of {allowed}, not {given!r}.")
    root = load_design(file_path, BOARD)
    layer = _drawing_layer(root, layer)
    if layer == "Edge.Cuts":
        raise ValueError("Text on Edge.Cuts would be cut out of the board; use another layer.")
    mirror = layer.startswith("B.") if mirror is None else mirror
    justify = " ".join(w for w in (horizontal, vertical, "mirror" if mirror else "center")
                       if w != "center")
    text_uuid = pcb._new_uuid()
    root.children.append(parse(
        f'(gr_text "{esc(text)}" (at {x} {y} {angle}) '
        f'(layer "{layer}"{" knockout" if knockout else ""}) (uuid "{text_uuid}") '
        f'(effects (font (size {size} {size}) (thickness {thickness})'
        f'{" (bold yes)" if bold else ""}{" (italic yes)" if italic else ""})'
        f'{f" (justify {justify})" if justify else ""}))'
    ))
    write_file(file_path, root)
    return text_uuid


def _drawing_layer(root: SexpList, layer: str) -> str:
    table = items.layer_table(root.find("layers"))
    return items.match_layers({e["name"]: e["user_name"] or e["name"] for e in table}, [layer])[0]


@edits(BOARD)
def add_graphic(
    file_path: str, shape: str, layer: str, *, start: Sequence[float] | None = None,
    end: Sequence[float] | None = None, mid: Sequence[float] | None = None,
    center: Sequence[float] | None = None, radius: float | None = None,
    points: Points | None = None, width: float = 0.15, filled: bool = False,
) -> str:
    """Draw a line, rect, circle, arc or polygon on a layer without copper. Returns its UUID."""
    needs = {"line": {"start", "end"}, "rect": {"start", "end"}, "circle": {"center", "radius"},
             "arc": {"start", "mid", "end"}, "polygon": {"points"}}
    given = {k for k, v in {"start": start, "end": end, "mid": mid, "center": center,
                            "radius": radius, "points": points}.items() if v is not None}
    if shape not in needs:
        raise ValueError(f"shape must be one of {', '.join(needs)}, not {shape!r}.")
    if given != needs[shape]:
        raise ValueError(f"A {shape} takes exactly {', '.join(sorted(needs[shape]))}.")
    if filled and shape in ("line", "arc"):
        raise ValueError(f"A {shape} can't be filled.")
    validate.size(width, "width", allow_zero=filled)
    body = _shape_text(shape, start, mid, end, center, radius, points)
    root = load_design(file_path, BOARD)
    layer = _drawing_layer(root, layer)
    if layer.endswith(".Cu"):
        raise ValueError(
            f"{layer} is copper. Use pcb_add_trace or pcb_add_zone, which have a net.")
    fill = f" (fill {'solid' if filled else 'none'})" if shape not in ("line", "arc") else ""
    graphic_uuid = pcb._new_uuid()
    root.children.append(parse(
        f'({body} (stroke (width {width}) (type solid)){fill} (layer "{layer}") '
        f'(uuid "{graphic_uuid}"))'))
    write_file(file_path, root)
    return graphic_uuid


def _shape_text(shape, start, mid, end, center, radius, points) -> str:
    if shape == "circle":
        (x, y), = validate.points([center], 1, "center")
        return (f"gr_circle (center {x} {y}) "
                f"(end {round(x + validate.size(radius, 'radius'), 6)} {y})")
    if shape == "polygon":
        corners = validate.points(points, 3, "A polygon")
        return f'gr_poly (pts {" ".join(f"(xy {x} {y})" for x, y in corners)})'
    ends = validate.points([p for p in (start, mid, end) if p is not None], 2, shape)
    if ends[0] == ends[-1]:
        raise ValueError("start and end are the same point.")
    if shape == "arc" and geometry.arc_circle(*ends) is None:
        raise ValueError("start, mid and end of an arc must not be in line.")
    tags = ("start", "mid", "end") if shape == "arc" else ("start", "end")
    return f"gr_{shape} " + " ".join(f"({tag} {x} {y})" for tag, (x, y) in zip(tags, ends))


GRAPHIC_TAGS = (
    "gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve", "gr_text", "gr_text_box",
    "dimension", "image", "target",
)


# ── Board cutouts ───────────────────────────────────────────────────────────


@edits(BOARD)
def add_board_cutouts(file_path: str, cutouts: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """Add openings inside the existing outline. Returns the UUIDs of each one's shapes."""
    if not cutouts:
        raise ValueError("Give a list of at least one cutout.")
    root = load_design(file_path, BOARD)
    existing = geometry.edge_loops(root)
    if not existing:
        raise ValueError("This board has no outline yet. Use pcb_set_board_outline.")
    loops = board_outline.make_cutouts(cutouts, existing[0], existing[1:])
    for loop in loops:
        root.children += loop.shapes
    write_file(file_path, root)
    return [[items.item_uuid(node) for node in loop.shapes] for loop in loops]


# ── Stitching vias ──────────────────────────────────────────────────────────


def _within_custom_rules(
    file_path: str, root: SexpList, net: str, spots: list, size: float, drill: float,
) -> list:
    """The spots where KiCad's DRC accepts a via, tried out on a copy of the board.

    If two vias break a rule only together, one of them stays. DRC stops
    counting at 199 violations of a kind, so it runs until it finds no more.
    """
    for _ in range(_MAX_DRC_ROUNDS):
        bad = _rejected(file_path, root, net, spots, size, drill)
        if not bad:
            return spots
        spots = [spot for i, spot in enumerate(spots) if i not in bad]
        if not spots:
            return []
    raise ValueError("Too many vias break the project's custom rules to sort out which can stay. "
                     "Use a larger spacing.")


def _rejected(
    file_path: str, root: SexpList, net: str, spots: list, size: float, drill: float,
) -> set[int]:
    """Indexes of spots whose via DRC finds fault with; of two in conflict, only one."""
    root = copy.deepcopy(root)
    index = {pcb._add_via_to_root(root, net, x, y, size, drill): i
             for i, (x, y) in enumerate(spots)}
    with tempfile.TemporaryDirectory(prefix="kicad_mcp_") as tmp:
        trial = str(project.copy_with_settings(file_path, root, Path(tmp) / "trial"))
        cli.fill_zones(trial)  # zones of other nets make room for the vias
        violations = [v for v in cli.run_full_drc(trial)
                      if v.category == "violation" and v.severity != "exclusion"]
    bad: set[int] = set()
    for violation in violations:
        vias = [index[i.uuid] for i in violation.items if i.uuid in index]
        if vias and not bad.intersection(vias):
            bad.add(max(vias))
    counts = Counter(v.type for v in violations)
    full = [kind for kind, n in counts.items() if n >= _DRC_LIMIT]
    if full and not bad:
        raise ValueError(
            f"The board already has {_DRC_LIMIT} or more DRC violations of the kind "
            f"{', '.join(full)}, where KiCad stops counting, so the vias can't be checked against "
            "the custom rules. Fix those first.")
    return bad


@edits(BOARD)
def add_stitching_vias(
    file_path: str, zone_uuid: str, spacing: float = 5.0, size: float = 0.6, drill: float = 0.3,
    clearance: float = 0, max_vias: int = 300, dry_run: bool = False,
) -> dict[str, Any]:
    """Add vias on a grid where a filled zone overlaps its net's copper on another layer.

    Raises if none fit, or more than max_vias.
    """
    validate.drilled(size, drill, "size")
    validate.size(clearance, "clearance", allow_zero=True)
    max_vias = validate.count(max_vias, "max_vias")
    if validate.size(spacing, "spacing") < size:
        raise ValueError(f"spacing ({spacing} mm) must be at least size ({size} mm).")
    root = load_design(file_path, BOARD)
    zone = items.pick_by_uuid(root.find_all("zone"), zone_uuid)
    if zone is None:
        raise ValueError(f"No zone {zone_uuid} on this board.")
    if zone.find("keepout") is not None or not items.number(zone, "net"):
        raise ValueError(f"Zone {zone_uuid} has no net.")

    found = board_queries.ask_kicad(
        "stitching", file_path, timeout=300, zone_uuid=items.item_uuid(zone), spacing=spacing,
        size=size, drill=drill, clearance=clearance)
    if found.get("unfilled"):
        raise ValueError(f"Zone {zone_uuid} is not filled. Run pcb_fill_zones first.")
    if low := found.get("too_small"):
        raise ValueError("Below this board's design rules: " + ", ".join(
            f"{name} must be at least {value} mm" for name, value in low.items()) + ".")
    spots, skipped = found["spots"], found["skipped"]
    if spots and len(spots) <= max_vias and project.has_custom_rules(file_path):
        allowed = _within_custom_rules(file_path, root, found["net"], spots, size, drill)
        if len(allowed) < len(spots):
            skipped["rejected by DRC, with the custom rules"] = len(spots) - len(allowed)
        spots = allowed
    if not spots:
        raise ValueError(f"No via fits. Grid points were rejected for these reasons: {skipped}.")
    if len(spots) > max_vias:
        raise ValueError(
            f"{len(spots)} vias would fit, more than max_vias ({max_vias}). Raise it, or use a "
            "larger spacing.")
    if not dry_run:
        for x, y in spots:
            pcb._add_via_to_root(root, found["net"], x, y, size, drill)
        write_file(file_path, root)
    return {"net": found["net"], "vias": len(spots), "positions": spots, "skipped": skipped,
            "dry_run": dry_run}
