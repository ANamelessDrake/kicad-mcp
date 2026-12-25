"""Schematic file (.kicad_sch) operations.

Provides functions to read, create, and modify KiCad 8 schematic files
by manipulating their S-expression representation.
"""

from __future__ import annotations

import copy
import math
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import library, libtables, validate, wiring
from .design_edits import (  # noqa: F401
    annotate,
    rename_label,
    rename_reference,
    set_part_flags,
)
from .guard import SCHEMATIC, edits
from .hierarchy import SheetReferences, node_uuid, sheet_file, sheet_name
from .sexp_parser import (
    QuotedString,
    SexpList,
    escape_sexp_string as esc,
    load_design,
    parse,
    write_file,
)
from .types import (
    BusEntryInfo,
    LabelInfo,
    MarkInfo,
    PinInfo,
    Point,
    SchematicData,
    SheetInfo,
    SheetPinInfo,
    SymbolInstance,
    TextInfo,
    WireInfo,
)
from .wiring import insert_item as _insert_item

# Default schematic grid: 1.27 mm (50 mil). KiCad requires exact coordinate
# matches for connections, and standard library pins sit on this grid.
_GRID = 1.27

PIN_TYPES = frozenset({
    "input", "output", "bidirectional", "tri_state", "passive", "free",
    "unspecified", "power_in", "power_out", "open_collector", "open_emitter",
    "no_connect",
})

# Top-level nodes that precede drawable items in a KiCad 8 schematic.
_HEADER_TAGS = frozenset({
    "version", "generator", "generator_version", "uuid", "paper", "title_block",
    "lib_symbols",
})


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _snap_to_grid(value: float, grid: float = _GRID) -> float:
    """Snap a coordinate to the nearest KiCad grid point."""
    return round(round(value / grid) * grid, 4)


def _snap(value: float, snap: bool, name: str = "Coordinate") -> float:
    value = validate.coordinate(value, name, validate.SCHEMATIC_LIMIT_MM)
    return _snap_to_grid(value) if snap else round(value, 4)


def _item_position(item: dict, what: str, snap: bool) -> tuple[float, float]:
    """Read and snap the x and y of one entry in a batch call."""
    return (
        _snap(validate.field(item, "x", what), snap, f"{what} x"),
        _snap(validate.field(item, "y", what), snap, f"{what} y"),
    )


def _make_empty_schematic() -> SexpList:
    """Create a minimal empty schematic S-expression tree."""
    return parse(
        '(kicad_sch (version 20231120) (generator "kicad_mcp") '
        f'(generator_version "8.0") (uuid "{_new_uuid()}") '
        '(paper "A4") '
        "(lib_symbols) "
        '(sheet_instances (path "/" (page "1"))))'
    )


def _load(file_path: str) -> SexpList:
    return load_design(file_path, SCHEMATIC)


def _load_or_create(file_path: str) -> SexpList:
    if Path(file_path).exists():
        return _load(file_path)
    return _make_empty_schematic()


def _read_at(node: SexpList | None) -> tuple[float, float, float]:
    """Return (x, y, angle) from a node's (at ...) child."""
    at_node = node.find("at") if node is not None else None
    if at_node is None:
        return 0.0, 0.0, 0.0
    c = at_node.children
    x = float(c[1]) if len(c) >= 2 else 0.0
    y = float(c[2]) if len(c) >= 3 else 0.0
    rot = float(c[3]) if len(c) >= 4 else 0.0
    return x, y, rot


def _int_value(node: SexpList, tag: str, default: int) -> int:
    child = node.find(tag)
    if child is not None and len(child.children) >= 2:
        try:
            return int(child.children[1])
        except (TypeError, ValueError):
            return default
    return default


def _symbol_unit(sym: SexpList) -> int:
    return _int_value(sym, "unit", 1)


def _symbol_body_style(sym: SexpList) -> int:
    return _int_value(sym, "body_style", _int_value(sym, "convert", 1))


def _symbol_mirror(sym: SexpList) -> str | None:
    node = sym.find("mirror")
    if node is not None and len(node.children) >= 2:
        return str(node.children[1])
    return None


def _property_value(node: SexpList, name: str) -> str:
    prop = _lib_property(node, name)
    return str(prop.children[2]) if prop is not None else ""


def _symbol_lib_id(sym: SexpList) -> str:
    node = sym.find("lib_id")
    return str(node.children[1]) if node and len(node.children) >= 2 else ""


def _symbol_lib_key(sym: SexpList) -> str:
    """Name of the symbol's definition in lib_symbols.

    KiCad adds a (lib_name ...) when the design holds several versions of one
    library symbol; the definition is then stored under that name.
    """
    return str(sym.find_value("lib_name") or _symbol_lib_id(sym))


def _split_lib_id(lib_id: str) -> tuple[str, str]:
    parts = lib_id.split(":", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid lib_id {lib_id!r}: expected 'Library:Symbol'.")
    return parts[0], parts[1]


def _symbol_name(lib_id: str) -> str:
    """Symbol name without the library prefix (e.g. "GND" from "power:GND")."""
    return lib_id.split(":", 1)[1] if ":" in lib_id else lib_id


# ── Reading ─────────────────────────────────────────────────────────────────


_TITLE_FIELDS = ("title", "date", "rev", "company")


def _is_set(node: SexpList, tag: str, default: bool) -> bool:
    child = node.find(tag)
    if child is None:
        return default
    return len(child.children) < 2 or str(child.children[1]) == "yes"


def _point(node: SexpList | None) -> Point:
    if node is None or len(node.children) < 3:
        return Point(0.0, 0.0)
    return Point(float(node.children[1]), float(node.children[2]))


def _read_title_block(root: SexpList) -> dict[str, str]:
    """Title block fields; the numbered comments are keyed "comment1" to "comment9"."""
    block = root.find("title_block")
    if block is None:
        return {}
    fields = {tag: str(block.find_value(tag)) for tag in _TITLE_FIELDS
              if block.find_value(tag) is not None}
    for node in block.find_all("comment"):
        if len(node.children) >= 3:
            fields[f"comment{node.children[1]}"] = str(node.children[2])
    return fields


def _read_symbol(sym: SexpList, references: SheetReferences) -> SymbolInstance:
    x, y, rot = _read_at(sym)
    refs = references.all_references(sym)
    return SymbolInstance(
        uuid=node_uuid(sym), lib_id=_symbol_lib_id(sym), reference=refs[0][1],
        value=_property_value(sym, "Value"), footprint=_property_value(sym, "Footprint"),
        position=Point(x, y), rotation=rot,
        pins=[PinInfo(number=str(pin.children[1]), uuid=node_uuid(pin))
              for pin in sym.find_all("pin") if len(pin.children) >= 2],
        unit=_symbol_unit(sym), mirror=_symbol_mirror(sym),
        dnp=_is_set(sym, "dnp", False), in_bom=_is_set(sym, "in_bom", True),
        on_board=_is_set(sym, "on_board", True),
        exclude_from_sim=_is_set(sym, "exclude_from_sim", False),
        references={use.name: ref for use, ref in refs} if len(refs) > 1 else None,
    )


def _read_sheet(sheet: SexpList) -> SheetInfo:
    instances = sheet.find("instances") or SexpList()
    return SheetInfo(
        uuid=node_uuid(sheet), name=sheet_name(sheet), file=sheet_file(sheet),
        position=_point(sheet.find("at")), size=_point(sheet.find("size")),
        pins=[SheetPinInfo(node_uuid(pin), str(pin.children[1]), str(pin.children[2]),
                           _point(pin.find("at")))
              for pin in sheet.find_all("pin") if len(pin.children) >= 3],
        pages=[str(path.find_value("page")) for project in instances.find_all("project")
               for path in project.find_all("path") if path.find("page") is not None],
    )


def _read_lines(root: SexpList, tag: str) -> list[WireInfo]:
    return [
        WireInfo(node_uuid(wire), [_point(xy) for xy in (wire.find("pts") or SexpList()).find_all("xy")])
        for wire in root.find_all(tag)
    ]


def read_schematic(file_path: str) -> SchematicData:
    """Read and parse a .kicad_sch file into structured data."""
    root = _load(file_path)
    references = SheetReferences(file_path, root)
    data = SchematicData(
        symbols=[_read_symbol(sym, references) for sym in root.find_all("symbol")],
        wires=_read_lines(root, "wire"),
        buses=_read_lines(root, "bus"),
        junctions=[MarkInfo(node_uuid(n), _point(n.find("at"))) for n in root.find_all("junction")],
        no_connects=[MarkInfo(node_uuid(n), _point(n.find("at")))
                     for n in root.find_all("no_connect")],
        sheets=[_read_sheet(sheet) for sheet in root.find_all("sheet")],
        paper=str(root.find_value("paper") or ""),
        title_block=_read_title_block(root),
    )

    for label_tag in ("label", "global_label", "hierarchical_label"):
        for lbl in root.find_all(label_tag):
            if len(lbl.children) >= 2:
                x, y, rot = _read_at(lbl)
                shape = lbl.find_value("shape")
                data.labels.append(LabelInfo(
                    uuid=node_uuid(lbl), name=str(lbl.children[1]), position=Point(x, y),
                    rotation=rot, label_type=label_tag,
                    shape=None if shape is None else str(shape),
                ))

    for entry in root.find_all("bus_entry"):
        start, size = _point(entry.find("at")), _point(entry.find("size"))
        end = Point(round(start.x + size.x, 4), round(start.y + size.y, 4))
        data.bus_entries.append(BusEntryInfo(node_uuid(entry), start, end))

    for tag in ("text", "text_box"):
        for text in root.find_all(tag):
            if len(text.children) >= 2:
                x, y, rot = _read_at(text)
                data.texts.append(TextInfo(
                    uuid=node_uuid(text), text=str(text.children[1]), position=Point(x, y),
                    rotation=rot, size=_point(text.find("size")) if tag == "text_box" else None,
                ))

    return data


# ── Library symbols ─────────────────────────────────────────────────────────


def _find_lib_symbol(root: SexpList, lib_id: str) -> SexpList | None:
    lib_symbols = root.find("lib_symbols")
    if lib_symbols is None:
        return None
    for child in lib_symbols.children:
        if isinstance(child, SexpList) and child.tag == "symbol":
            if len(child.children) >= 2 and str(child.children[1]) == lib_id:
                return child
    return None


def _get_or_create_lib_symbols(root: SexpList) -> SexpList:
    lib_symbols = root.find("lib_symbols")
    if lib_symbols is not None:
        return lib_symbols
    lib_symbols = SexpList(["lib_symbols"])
    insert_at = 1
    for i, child in enumerate(root.children):
        if isinstance(child, SexpList) and child.tag in _HEADER_TAGS:
            insert_at = i + 1
    root.children.insert(insert_at, lib_symbols)
    return lib_symbols


def _ensure_lib_symbol(
    root: SexpList, lib_id: str, project_dir: Path | None = None
) -> SexpList:
    """Ensure the lib_symbols block contains the definition for lib_id.

    Loads it from KiCad's installed libraries if the schematic doesn't have
    it yet. Raises ValueError if the symbol exists in neither place, rather
    than inserting a pin-less stub that would silently never connect.
    """
    existing = _find_lib_symbol(root, lib_id)
    if existing is not None:
        return existing

    symbol_def = _load_lib_symbol_from_disk(lib_id, project_dir)
    if symbol_def is None:
        raise ValueError(_missing_symbol_message(lib_id, project_dir))

    _get_or_create_lib_symbols(root).children.append(symbol_def)
    return symbol_def


def _missing_symbol_message(lib_id: str, project_dir: Path | None = None) -> str:
    searched = f"in the KiCad symbol libraries at {library.symbol_dir()}"
    if ":" in lib_id:
        try:
            lib = libtables.resolve_library("symbol", lib_id.split(":", 1)[0], project_dir)
        except ValueError:
            lib = None  # the hint below reports the unreadable table
        if lib is not None and lib.usable:
            searched = f"in the {lib.source} library {lib.path}"
    msg = f"Symbol {lib_id!r} not found in the schematic or {searched}."
    if ":" in lib_id:
        lib_name, name = lib_id.split(":", 1)
        msg += libtables.missing_library_hint("symbol", lib_id, project_dir)
        if lib_name == "power" and not name.startswith(("+", "-")):
            alt = f"power:+{name}"
            if _load_lib_symbol_from_disk(alt, project_dir) is not None:
                return msg + f" Did you mean {alt!r}?"
    msg += " Use list_symbols to search, or schematic_add_lib_symbol for a custom part."
    return msg


def _load_lib_symbol_from_disk(
    lib_id: str, project_dir: Path | None = None
) -> SexpList | None:
    """Load a self-contained symbol definition from the libraries the project sees."""
    if ":" not in lib_id:
        return None
    lib_name, symbol_name = lib_id.split(":", 1)
    symbol = library.load_symbol(lib_name, symbol_name, project_dir)
    if symbol is None:
        return None
    # Re-tag with full lib_id for the schematic's lib_symbols block
    symbol.children[1] = QuotedString(lib_id)
    return symbol


_SUB_SYMBOL_RE = re.compile(r"^(.*)_(\d+)_(\d+)$")


def _sub_symbols(lib_sym: SexpList, unit: int, body_style: int = 1) -> list[SexpList]:
    """Unit sub-symbols that apply to the given unit and body style.

    Sub-symbols are named NAME_U_S; U == 0 applies to every unit and
    S == 0 to every body style.
    """
    subs: list[SexpList] = []
    for sub in lib_sym.find_all("symbol"):
        if len(sub.children) < 2:
            continue
        m = _SUB_SYMBOL_RE.match(str(sub.children[1]))
        if not m:
            continue
        u, s = int(m.group(2)), int(m.group(3))
        if u in (0, unit) and s in (0, body_style):
            subs.append(sub)
    return subs


def _lib_symbol_units(lib_sym: SexpList) -> set[int]:
    """Unit numbers (>= 1) defined by a lib symbol; {1} for single-unit symbols."""
    units: set[int] = set()
    for sub in lib_sym.find_all("symbol"):
        if len(sub.children) >= 2:
            m = _SUB_SYMBOL_RE.match(str(sub.children[1]))
            if m and int(m.group(2)) > 0:
                units.add(int(m.group(2)))
    return units or {1}


def _resolve_extends(root: SexpList, lib_sym: SexpList, lib_id: str) -> SexpList:
    """Follow a top-level (extends ...) to its parent inside lib_symbols."""
    extends_node = lib_sym.find("extends")
    if extends_node is None or len(extends_node.children) < 2:
        return lib_sym
    parent_name = str(extends_node.children[1])
    candidates = [parent_name]
    if ":" in lib_id and ":" not in parent_name:
        candidates.insert(0, f"{lib_id.split(':', 1)[0]}:{parent_name}")
    for cand in candidates:
        parent = _find_lib_symbol(root, cand)
        if parent is not None:
            return parent
    return lib_sym


def _get_lib_symbol_pins(
    root: SexpList, lib_id: str, unit: int = 1, body_style: int = 1
) -> list[dict]:
    """Extract pin positions from a lib_symbols definition.

    Returns list of {pin_number, pin_name, x, y} in symbol-local coordinates
    (Y up). Includes pins shared by all units (the NAME_0_S sub-symbols).
    """
    lib_sym = _find_lib_symbol(root, lib_id)
    if lib_sym is None:
        return []
    lib_sym = _resolve_extends(root, lib_sym, lib_id)

    pins: list[dict] = []
    for sub in _sub_symbols(lib_sym, unit, body_style):
        pins.extend(_extract_pins_from_subsymbol(sub))
    return pins


def _extract_pins_from_subsymbol(sub: SexpList) -> list[dict]:
    """Extract pin info from a sub-symbol node."""
    pins: list[dict] = []
    for pin in sub.find_all("pin"):
        at_node = pin.find("at")
        if not at_node or len(at_node.children) < 3:
            continue
        px = float(at_node.children[1])
        py = float(at_node.children[2])

        number_node = pin.find("number")
        pin_number = str(number_node.children[1]) if number_node and len(number_node.children) >= 2 else ""

        name_node = pin.find("name")
        pin_name = str(name_node.children[1]) if name_node and len(name_node.children) >= 2 else ""
        if pin_name == "~":  # KiCad's spelling of "no name"
            pin_name = ""

        pins.append({
            "pin_number": pin_number,
            "pin_name": pin_name,
            "x": px,
            "y": py,
        })
    return pins


# ── Coordinate transforms ───────────────────────────────────────────────────


def _symbol_offset(
    px: float, py: float, rotation: float, mirror: str | None = None
) -> tuple[float, float]:
    """Map a symbol-local point (Y up) to an offset from the symbol origin.

    Matches KiCad (verified against kicad-cli netlists): the Y axis is
    flipped, then the symbol is rotated counterclockwise on screen by
    `rotation`, then mirrored ("x" flips vertically, "y" horizontally).
    """
    x, y = px, -py
    rad = math.radians(rotation % 360)
    c = round(math.cos(rad), 12)
    s = round(math.sin(rad), 12)
    x, y = x * c + y * s, -x * s + y * c
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return x, y


def _turn_offset(
    dx: float, dy: float, old: tuple[float, str | None], new: tuple[float, str | None]
) -> tuple[float, float]:
    """Move an offset from a symbol's origin along when the symbol is turned.

    old and new are (rotation, mirror). Text angles and justification stay as
    they are in the file: KiCad stores them for the unrotated symbol.
    """
    rotation, mirror = old
    if mirror == "x":
        dy = -dy
    elif mirror == "y":
        dx = -dx
    # _symbol_offset takes y pointing up, offsets have it pointing down
    dx, dy = _symbol_offset(dx, -dy, -rotation)
    return _symbol_offset(dx, -dy, *new)


def _transform_pin_to_schematic(
    comp_x: float, comp_y: float, comp_rot: float,
    pin_x: float, pin_y: float, mirror: str | None = None,
) -> tuple[float, float]:
    """Transform a pin position from symbol coordinates to schematic coordinates."""
    dx, dy = _symbol_offset(pin_x, pin_y, comp_rot, mirror)
    return (round(comp_x + dx, 4), round(comp_y + dy, 4))


# ── Placement ───────────────────────────────────────────────────────────────


_DEFAULT_EFFECTS = "(effects (font (size 1.27 1.27)))"
_HIDDEN_EFFECTS = "(effects (font (size 1.27 1.27)) (hide yes))"
_INSTANCE_FIELDS = ("Reference", "Value", "Footprint", "Datasheet", "Description")


def _lib_property(lib_sym: SexpList, name: str) -> SexpList | None:
    for prop in lib_sym.find_all("property"):
        if len(prop.children) >= 3 and str(prop.children[1]) == name:
            return prop
    return None


def _flag(lib_sym: SexpList, tag: str, default: str) -> str:
    node = lib_sym.find(tag)
    if node is not None and len(node.children) >= 2:
        return str(node.children[1])
    return default


def _build_symbol_node(
    root: SexpList,
    lib_sym: SexpList,
    lib_id: str,
    reference: str,
    value: str | None,
    footprint: str | None,
    x: float,
    y: float,
    rotation: float,
    unit: int,
    mirror: str | None = None,
) -> SexpList:
    """Build a placed-symbol node from its lib_symbols definition.

    Field positions and visibility come from the library definition
    (transformed like the pins), and a (pin ...) entry is created for every
    pin of the chosen unit. The caller adds the (instances ...) block.
    """
    sym_uuid = _new_uuid()
    field_values = {
        "Reference": reference,
        "Value": value,
        "Footprint": footprint,
        "Datasheet": None,
        "Description": None,
    }

    node = parse(
        f'(symbol (lib_id "{esc(lib_id)}") (at {x} {y} {rotation}) (unit {unit}) '
        f'(exclude_from_sim {_flag(lib_sym, "exclude_from_sim", "no")}) '
        f'(in_bom {_flag(lib_sym, "in_bom", "yes")}) '
        f'(on_board {_flag(lib_sym, "on_board", "yes")}) (dnp no) '
        f'(uuid "{sym_uuid}"))'
    )
    _set_mirror(node, mirror)
    for name in _INSTANCE_FIELDS:
        lib_prop = _lib_property(lib_sym, name)
        val = field_values[name]
        if val is None:
            val = str(lib_prop.children[2]) if lib_prop is not None else ""
        effects_node = lib_prop.find("effects") if lib_prop is not None else None
        if lib_prop is not None:
            fx, fy, fangle = _read_at(lib_prop)
            dx, dy = _symbol_offset(fx, fy, rotation, mirror)
        else:
            dx, dy, fangle = 0.0, 0.0, 0.0
        prop = parse(
            f'(property "{name}" "{esc(val)}" '
            f'(at {round(x + dx, 4)} {round(y + dy, 4)} {fangle}))'
        )
        if effects_node is not None:
            prop.append(copy.deepcopy(effects_node))
        elif name in ("Reference", "Value"):
            prop.append(parse(_DEFAULT_EFFECTS))
        else:
            prop.append(parse(_HIDDEN_EFFECTS))
        node.append(prop)

    seen: set[str] = set()
    for sub in _sub_symbols(_resolve_extends(root, lib_sym, lib_id), unit):
        for pin in _extract_pins_from_subsymbol(sub):
            num = pin["pin_number"]
            if num and num not in seen:
                seen.add(num)
                node.append(parse(f'(pin "{esc(num)}" (uuid "{_new_uuid()}"))'))

    return node


def _check_mirror(mirror: str | None) -> str | None:
    """Accept "x", "y", or "none" and None for not mirrored."""
    if mirror not in (None, "none", "x", "y"):
        raise ValueError(f"mirror must be 'x', 'y' or 'none', not {mirror!r}.")
    return None if mirror == "none" else mirror


def _set_mirror(sym: SexpList, mirror: str | None) -> None:
    node = sym.find("mirror")
    if node is not None:
        sym.remove_child(node)
    if mirror is not None:
        at = next(i for i, c in enumerate(sym.children) if isinstance(c, SexpList) and c.tag == "at")
        sym.children.insert(at + 1, SexpList(["mirror", mirror]))


def _check_unit(lib_sym: SexpList, lib_id: str, unit: int) -> None:
    units = _lib_symbol_units(lib_sym)
    if unit not in units:
        raise ValueError(
            f"Unit {unit} does not exist on {lib_id!r}; available units: {sorted(units)}."
        )


@dataclass(frozen=True)
class _PlacedPin:
    """A symbol or sheet pin where a wire can connect."""

    point: wiring.Key
    owner: SexpList  # the symbol or sheet
    number: str  # a sheet pin's name


def _symbol_pins(root: SexpList, sym: SexpList) -> list[_PlacedPin]:
    x, y, rotation = _read_at(sym)
    mirror = _symbol_mirror(sym)
    return [
        _PlacedPin(
            wiring.key(*_transform_pin_to_schematic(x, y, rotation, p["x"], p["y"], mirror)),
            sym, p["pin_number"],
        )
        for p in _get_lib_symbol_pins(
            root, _symbol_lib_key(sym), _symbol_unit(sym), _symbol_body_style(sym))
    ]


def _sheet_pins(sheet: SexpList) -> list[_PlacedPin]:
    return [
        _PlacedPin(wiring.key(*_read_at(pin)[:2]), sheet, str(pin.children[1]))
        for pin in sheet.find_all("pin") if len(pin.children) >= 2
    ]


def _all_pins(root: SexpList) -> list[_PlacedPin]:
    pins = [p for sym in root.find_all("symbol") for p in _symbol_pins(root, sym)]
    return pins + [p for sheet in root.find_all("sheet") for p in _sheet_pins(sheet)]


def _open_wiring(root: SexpList, pins: list[_PlacedPin] | None = None) -> wiring.Wiring:
    owners: dict[wiring.Key, set[int]] = {}
    for pin in _all_pins(root) if pins is None else pins:
        owners.setdefault(pin.point, set()).add(id(pin.owner))
    return wiring.Wiring(root, owners)


def _wiring_report(wires: wiring.Wiring, ends: Iterable[wiring.Key] = ()) -> dict:
    """What an edit did to the wires, leaving out whatever is empty."""
    report = {
        "junctions_added": wires.junctions_added,
        "junctions_removed": wires.junctions_removed,
        "open_ends": wires.open_ends(ends),
    }
    return {name: [wiring.position(p) for p in points] for name, points in report.items() if points}


def _connect_symbols(root: SexpList, nodes: list[SexpList]) -> dict:
    """Connect new symbols to the wires their pins lie on."""
    pins = _all_pins(root)
    added = {id(node) for node in nodes}
    wires = _open_wiring(root, pins)
    wires.connect(p.point for p in pins if id(p.owner) in added)
    return _wiring_report(wires)


def _add_symbol(
    root: SexpList, references: SheetReferences, lib_id: str, reference: str,
    value: str | None, footprint: str | None, x: float, y: float,
    rotation: float = 0, unit: int = 1, mirror: str | None = None,
) -> SexpList:
    """Build a symbol, give it its references and insert it."""
    rotation = validate.right_angle(rotation)
    lib_sym = _ensure_lib_symbol(root, lib_id, references.folder)
    _check_unit(lib_sym, lib_id, unit)
    node = _build_symbol_node(
        root, lib_sym, lib_id, reference, value, footprint, x, y, rotation, unit,
        _check_mirror(mirror),
    )
    references.assign(node, reference)
    _insert_item(root, node)
    return node


def _reused_references(references: SheetReferences, nodes: list[SexpList]) -> dict:
    """{"references": {uuid: {sheet: reference}}} if the sheet is used more than once."""
    if len(references.uses[0]) < 2:
        return {}
    return {"references": {
        node_uuid(n): {use.name: ref for use, ref in references.all_references(n)} for n in nodes
    }}


@edits(SCHEMATIC, create=True)
def place_symbols(file_path: str, symbols: list[dict]) -> dict:
    """Place component symbols in a single file read/write cycle.

    Each dict needs lib_id, reference, x and y, and can have value (default:
    the library's), footprint, rotation, unit and mirror. Pins that land on a wire are
    connected to it.

    Returns {uuids}, plus "references" for a sheet that is used more than once
    and "junctions_added". Raises ValueError, without placing anything, if a
    symbol can't be found, a unit doesn't exist, or a reference and unit are
    already placed anywhere in the design.
    """
    root = _load_or_create(file_path)
    references = SheetReferences(file_path, root)
    nodes: list[SexpList] = []
    for i, item in enumerate(symbols):
        what = f"symbols[{i}]"
        lib_id = validate.field(item, "lib_id", what)
        _split_lib_id(lib_id)
        nodes.append(_add_symbol(
            root, references, lib_id, validate.field(item, "reference", what),
            item.get("value"), item.get("footprint"), *_item_position(item, what, True),
            item.get("rotation", 0), item.get("unit", 1), item.get("mirror"),
        ))
    report = _connect_symbols(root, nodes)
    write_file(file_path, root)
    return {"uuids": [node_uuid(n) for n in nodes],
            **_reused_references(references, nodes), **report}


def place_symbol(
    file_path: str,
    lib_id: str,
    reference: str,
    value: str,
    footprint: str,
    x: float,
    y: float,
    rotation: float = 0,
    unit: int = 1,
) -> str:
    """Place one component symbol, see place_symbols. Returns the UUID."""
    return place_symbols(file_path, [{
        "lib_id": lib_id, "reference": reference, "value": value, "footprint": footprint,
        "x": x, "y": y, "rotation": rotation, "unit": unit,
    }])["uuids"][0]


def _describe_pins(
    pins: Iterable[_PlacedPin], references: SheetReferences
) -> list[dict[str, str]]:
    return [
        {"sheet": sheet_name(p.owner), "pin": p.number} if p.owner.tag == "sheet"
        else {"reference": references.reference(p.owner), "pin": p.number}
        for p in pins
    ]


def _wire_path(path: list[tuple[float, float]], snap: bool) -> list[wiring.Key]:
    points = [
        wiring.key(_snap(x, snap), _snap(y, snap))
        for x, y in validate.points(path, 2, "A wire", validate.SCHEMATIC_LIMIT_MM)
    ]
    points = [p for i, p in enumerate(points) if i == 0 or p != points[i - 1]]
    if len(points) < 2:
        raise ValueError("All wire segments were zero-length.")
    return points


@edits(SCHEMATIC)
def add_wires(
    file_path: str, wires: list[list[tuple[float, float]]], snap: bool = True
) -> dict:
    """Draw wires, each a list of (x, y) points, in one file read/write cycle.

    Wires connect like in KiCad's editor: where an end meets the middle of
    another wire, or a wire runs over a pin, the wire is split there and a
    junction dot added if three or more things meet. Wires that only cross stay
    unconnected.

    Returns {wires: [uuids of the segments of each wire], pins: every pin that
    lies on the wires}, plus "junctions_added" and "open_ends" (wire ends that
    touch nothing) if there are any.
    """
    paths = [_wire_path(path, snap) for path in wires]
    root = _load(file_path)
    result = _draw_wires(file_path, root, paths)
    write_file(file_path, root)
    return result


def _draw_wires(file_path: str, root: SexpList, paths: list[list[wiring.Key]]) -> dict:
    """Add wires to the tree and connect them. Returns what add_wires does."""
    pins = _all_pins(root)
    drawing = _open_wiring(root, pins)
    lines = [list(zip(path, path[1:])) for path in paths]
    nodes = [[drawing.add_wire(a, b) for a, b in line] for line in lines]
    touched = drawing.touched_by(segment for line in lines for segment in line)
    drawing.connect(touched)

    on_wire = set(touched)
    reached = [p for p in pins if p.point in on_wire]
    return {
        "wires": [
            list(dict.fromkeys(u for node in line for u in drawing.surviving(node)))
            for line in nodes
        ],
        "pins": _describe_pins(reached, SheetReferences(file_path, root)) if reached else [],
        **_wiring_report(drawing, [end for path in paths for end in (path[0], path[-1])]),
    }


def add_wire(file_path: str, points: list[tuple[float, float]], snap: bool = True) -> str:
    """Draw one wire, see add_wires. Returns the UUID of the last segment."""
    return add_wires(file_path, [points], snap)["wires"][0][-1]


@edits(SCHEMATIC)
def add_junction(file_path: str, x: float, y: float, snap: bool = True) -> dict:
    """Connect all wires that meet or cross at a point, with a junction dot.

    Returns {uuid, created}; created is False if there already was a junction.
    Raises ValueError if fewer than two wires or pins are there.
    """
    point = wiring.key(_snap(x, snap, "x"), _snap(y, snap, "y"))
    root = _load(file_path)
    wires = _open_wiring(root)
    if wires.things_at(point) < 2:
        where = wiring.position(point)
        raise ValueError(
            f"Nothing to connect at ({where['x']}, {where['y']}): a junction needs at least "
            "two wires or pins there."
        )
    created = point not in wires.junctions
    wires.join(point)
    write_file(file_path, root)
    return {"uuid": node_uuid(wires.junctions[point]), "created": created}


@edits(SCHEMATIC)
def add_missing_junctions(file_path: str) -> dict:
    """Connect every wire end or pin that lies on the middle of a wire.

    Repairs files in which wires were drawn without junctions: KiCad treats
    those as unconnected. Returns {junctions_added: [{x, y}], wires_split}.
    """
    root = _load(file_path)
    wires = _open_wiring(root)
    wires.connect(sorted(wires.connection_points()))
    if wires.junctions_added or wires.split_count:
        write_file(file_path, root)
    return {"junctions_added": [wiring.position(p) for p in wires.junctions_added],
            "wires_split": wires.split_count}


def _label_justify(rotation: int) -> str:
    """Horizontal justification KiCad pairs with a label angle.

    KiCad draws 0 and 180 (and 90 and 270) alike and takes the side the text
    extends to from the justification, so the two must agree.
    """
    return "right" if rotation in (180, 270) else "left"


def _label_node(name: str, x: float, y: float, rotation: float) -> SexpList:
    rotation = validate.right_angle(rotation)
    return parse(
        f'(label "{esc(name)}" (at {x} {y} {rotation}) '
        f'(effects (font (size 1.27 1.27)) (justify {_label_justify(rotation)} bottom)) '
        f'(uuid "{_new_uuid()}"))'
    )


@edits(SCHEMATIC)
def add_label(
    file_path: str, name: str, x: float, y: float, rotation: float = 0, snap: bool = True
) -> str:
    """Add a net label to the schematic. Returns the UUID."""
    root = _load(file_path)
    node = _label_node(name, _snap(x, snap, "x"), _snap(y, snap, "y"), rotation)
    _insert_item(root, node)
    write_file(file_path, root)
    return str(node.find("uuid").children[1])


@edits(SCHEMATIC)
def add_global_label(
    file_path: str, name: str, x: float, y: float, rotation: float = 0,
    snap: bool = True, shape: str = "input",
) -> str:
    """Add a global label to the schematic. Returns the UUID."""
    if shape not in ("input", "output", "bidirectional", "tri_state", "passive"):
        raise ValueError(f"Invalid global label shape {shape!r}.")
    rotation = validate.right_angle(rotation)
    x = _snap(x, snap, "x")
    y = _snap(y, snap, "y")

    root = _load(file_path)

    lbl_uuid = _new_uuid()
    lbl_sexp = (
        f'(global_label "{esc(name)}" (shape {shape}) (at {x} {y} {rotation}) '
        f'(effects (font (size 1.27 1.27)) (justify {_label_justify(rotation)})) '
        f'(uuid "{lbl_uuid}") '
        f'(property "Intersheetrefs" "${{INTERSHEET_REFS}}" (at {x} {y} 0) '
        f'(effects (font (size 1.27 1.27)) (hide yes))))'
    )
    _insert_item(root, parse(lbl_sexp))

    write_file(file_path, root)
    return lbl_uuid


@edits(SCHEMATIC)
def add_power_symbols_batch(
    file_path: str,
    symbols: list[dict],
    snap: bool = True,
) -> list[str]:
    """Add multiple power symbols in a single file read/write cycle.

    Each dict should have: name (str), x (float), y (float),
    and optionally rotation (float, default 0). Pins that land on a wire are
    connected to it. Returns list of UUIDs.
    """
    root = _load(file_path)
    references = SheetReferences(file_path, root)
    nodes: list[SexpList] = []
    for i, sym in enumerate(symbols):
        name = validate.field(sym, "name", f"symbols[{i}]")
        nodes.append(_add_symbol(
            root, references, f"power:{name}", "#PWR?", name, "",
            *_item_position(sym, f"symbols[{i}]", snap), sym.get("rotation", 0),
        ))
    _connect_symbols(root, nodes)
    write_file(file_path, root)
    return [node_uuid(n) for n in nodes]


def add_power_symbol(
    file_path: str, name: str, x: float, y: float, rotation: float = 0, snap: bool = True
) -> str:
    """Add a power port symbol (GND, +3V3, +5V, etc.) to the schematic. Returns the UUID."""
    return add_power_symbols_batch(
        file_path, [{"name": name, "x": x, "y": y, "rotation": rotation}], snap
    )[0]


def _no_connect_node(x: float, y: float) -> SexpList:
    return parse(f'(no_connect (at {x} {y}) (uuid "{_new_uuid()}"))')


@edits(SCHEMATIC)
def add_no_connect(file_path: str, x: float, y: float, snap: bool = True) -> str:
    """Add a no-connect flag at a pin position. Returns the UUID."""
    root = _load(file_path)
    node = _no_connect_node(_snap(x, snap, "x"), _snap(y, snap, "y"))
    _insert_item(root, node)
    write_file(file_path, root)
    return str(node.find("uuid").children[1])


@edits(SCHEMATIC)
def add_no_connects_batch(
    file_path: str, positions: list[dict], snap: bool = True
) -> list[str]:
    """Add multiple no-connect flags in a single file read/write cycle.

    Each dict should have: x (float), y (float).
    Returns list of UUIDs.
    """
    root = _load(file_path)

    uuids: list[str] = []
    for i, pos in enumerate(positions):
        node = _no_connect_node(*_item_position(pos, f"positions[{i}]", snap))
        _insert_item(root, node)
        uuids.append(str(node.find("uuid").children[1]))

    write_file(file_path, root)
    return uuids


def _select_unit(matches: list[SexpList], reference: str, unit: int | None) -> SexpList:
    """Pick one symbol instance among the units sharing a reference."""
    if unit is not None:
        for m in matches:
            if _symbol_unit(m) == unit:
                return m
        raise ValueError(
            f"{reference!r} has no unit {unit}; placed units: "
            f"{sorted(_symbol_unit(m) for m in matches)}."
        )
    if len(matches) > 1:
        raise ValueError(
            f"{reference!r} has multiple placed units "
            f"{sorted(_symbol_unit(m) for m in matches)}; pass unit to choose one."
        )
    return matches[0]


@edits(SCHEMATIC)
def relocate_symbol(
    file_path: str,
    reference: str,
    x: float,
    y: float,
    rotation: float | None = None,
    unit: int | None = None,
    mirror: str | None = None,
) -> dict:
    """Move a placed symbol, and optionally turn it; its fields go with it.

    Wires stay where they are. Pins that land on a wire are connected to it.
    For multi-unit parts, `unit` selects which placed unit to move. mirror is
    "x" (top to bottom), "y" (left to right) or "none"; None keeps it.

    Returns {moved}, plus "disconnected_pins" (pins that were attached to
    something at the old position, given as {pin, x, y}), "junctions_added",
    "junctions_removed" and "open_ends" if there are any.
    """
    x = _snap(x, True, "x")
    y = _snap(y, True, "y")
    root = _load(file_path)

    matches = SheetReferences(file_path, root).find(reference)
    if not matches:
        return {"moved": False}
    sym = _select_unit(matches, reference, unit)

    pins = _all_pins(root)
    others = {p.point for p in pins if p.owner is not sym}
    before = _open_wiring(root, pins)
    attached = [p for p in pins if p.owner is sym
                and (before.things_at(p.point, pins=False) or p.point in others)]

    _place_at(sym, x, y, rotation, _symbol_mirror(sym) if mirror is None else _check_mirror(mirror))

    moved_pins = _symbol_pins(root, sym)
    now = {(p.number, p.point) for p in moved_pins}
    left = [p for p in attached if (p.number, p.point) not in now]
    wires = _open_wiring(root)
    wires.tidy(p.point for p in left)
    wires.connect(p.point for p in moved_pins)
    write_file(file_path, root)

    result: dict = {"moved": True}
    if left:
        result["disconnected_pins"] = [{"pin": p.number, **wiring.position(p.point)} for p in left]
    return {**result, **_wiring_report(wires, [p.point for p in left])}


def _place_at(
    sym: SexpList, x: float, y: float, rotation: float | None, mirror: str | None
) -> None:
    """Set a symbol's position, rotation and mirroring and carry its fields along."""
    old_mirror = _symbol_mirror(sym)
    old_x, old_y, old_rot = _read_at(sym)
    new_rot = old_rot if rotation is None else validate.right_angle(rotation)
    at_node = sym.find("at")
    if at_node is None:
        sym.children.insert(2, parse(f"(at {x} {y} {new_rot})"))
    else:
        at_node.children = ["at", x, y, new_rot]

    if mirror != old_mirror:
        _set_mirror(sym, mirror)

    # Field positions in the file are absolute
    for prop in sym.find_all("property"):
        prop_at = prop.find("at")
        if prop_at is not None and len(prop_at.children) >= 3:
            dx, dy = float(prop_at.children[1]) - old_x, float(prop_at.children[2]) - old_y
            if (new_rot, mirror) != (old_rot, old_mirror):
                dx, dy = _turn_offset(dx, dy, (old_rot, old_mirror), (new_rot, mirror))
            prop_at.children[1:3] = [round(x + dx, 4), round(y + dy, 4)]


def move_symbol(
    file_path: str,
    reference: str,
    x: float,
    y: float,
    rotation: float | None = None,
    unit: int | None = None,
) -> bool:
    """Move a placed symbol, see relocate_symbol. Returns True if found."""
    return relocate_symbol(file_path, reference, x, y, rotation, unit)["moved"]


@edits(SCHEMATIC, create=True)
def add_lib_symbol(
    file_path: str,
    lib_id: str,
    pins: list[dict],
    rectangle: dict | None = None,
    properties: dict | None = None,
) -> bool:
    """Add a custom symbol definition to the schematic's lib_symbols section.

    Args:
        lib_id: Library ID (e.g., "RF:CC1101").
        pins: List of pin dicts with keys: number, name, type, x, y, rotation.
              type is one of PIN_TYPES; rotation one of 0, 90, 180, 270.
        rectangle: Optional body rectangle with x1, y1, x2, y2.
        properties: Optional dict of property name -> value (Reference, Value, etc.).

    Returns True if added, False if a symbol with this lib_id already exists.
    Raises ValueError on invalid pin definitions.
    """
    _split_lib_id(lib_id)
    if not pins:
        raise ValueError("A symbol needs at least one pin.")
    numbers = [str(p.get("number", "")) for p in pins]
    if any(not n for n in numbers):
        raise ValueError("Every pin needs a non-empty 'number'.")
    if len(set(numbers)) != len(numbers):
        raise ValueError("Pin numbers must be unique.")
    for pin in pins:
        ptype = pin.get("type", "passive")
        if ptype not in PIN_TYPES:
            raise ValueError(
                f"Invalid pin type {ptype!r} for pin {pin['number']}; "
                f"valid types: {', '.join(sorted(PIN_TYPES))}."
            )
        for key in ("x", "y"):
            validate.coordinate(pin.get(key, 0), f"Pin {pin['number']} {key}",
                                validate.SCHEMATIC_LIMIT_MM)
        if validate.number(pin.get("rotation", 0), "Pin rotation") % 360 not in (0, 90, 180, 270):
            raise ValueError(f"Pin {pin['number']} rotation must be 0, 90, 180 or 270.")
    for key in ("x1", "y1", "x2", "y2"):
        validate.coordinate((rectangle or {}).get(key, 0), f"rectangle {key}",
                            validate.SCHEMATIC_LIMIT_MM)

    root = _load_or_create(file_path)
    lib_symbols = _get_or_create_lib_symbols(root)

    if _find_lib_symbol(root, lib_id) is not None:
        return False

    sym_name = _symbol_name(lib_id)

    props = {"Reference": "U", "Value": sym_name, "Footprint": "", "Datasheet": "", "Description": ""}
    if properties:
        props.update({str(k): str(v) for k, v in properties.items()})

    prop_sexp_parts: list[str] = []
    for pname, pval in props.items():
        hide = "(hide yes)" if pname not in ("Reference", "Value") else ""
        prop_sexp_parts.append(
            f'(property "{esc(pname)}" "{esc(pval)}" (at 0 0 0) '
            f'(effects (font (size 1.27 1.27)) {hide}))'
        )
    props_str = " ".join(prop_sexp_parts)

    graphics = ""
    if rectangle:
        x1 = float(rectangle.get("x1", -5.08))
        y1 = float(rectangle.get("y1", -5.08))
        x2 = float(rectangle.get("x2", 5.08))
        y2 = float(rectangle.get("y2", 5.08))
        graphics = (
            f'(rectangle (start {x1} {y1}) (end {x2} {y2}) '
            f'(stroke (width 0.254) (type default)) (fill (type background)))'
        )

    pin_parts: list[str] = []
    for pin in pins:
        pnum = str(pin["number"])
        pname = str(pin.get("name", f"Pin_{pnum}"))
        ptype = pin.get("type", "passive")
        px = float(pin.get("x", 0))
        py = float(pin.get("y", 0))
        prot = float(pin.get("rotation", 0)) % 360
        pin_parts.append(
            f'(pin {ptype} line (at {px} {py} {prot}) (length 2.54) '
            f'(name "{esc(pname)}" (effects (font (size 1.27 1.27)))) '
            f'(number "{esc(pnum)}" (effects (font (size 1.27 1.27)))))'
        )
    pins_str = " ".join(pin_parts)

    sym_sexp = (
        f'(symbol "{esc(lib_id)}" (exclude_from_sim no) (in_bom yes) (on_board yes) '
        f'{props_str} '
        f'(symbol "{esc(sym_name)}_0_1" {graphics}) '
        f'(symbol "{esc(sym_name)}_1_1" {pins_str}))'
    )
    lib_symbols.children.append(parse(sym_sexp))

    write_file(file_path, root)
    return True


def _set_property_on_node(sym: SexpList, property_name: str, value: str) -> str | None:
    """Set or create a property on a symbol/lib_symbol node.

    Returns the old value if the property existed, or None if it was created.
    """
    for prop in sym.find_all("property"):
        if len(prop.children) >= 3 and str(prop.children[1]) == property_name:
            old_value = str(prop.children[2])
            prop.children[2] = QuotedString(value)
            return old_value

    # Property doesn't exist: create it with hidden defaults, at the symbol origin
    x, y, _rot = _read_at(sym)
    new_prop = parse(
        f'(property "{esc(property_name)}" "{esc(value)}" (at {x} {y} 0) '
        f'(effects (font (size 1.27 1.27)) (hide yes)))'
    )
    # Insert after the last existing property, before pins
    last_prop_idx = -1
    for i, child in enumerate(sym.children):
        if isinstance(child, SexpList) and child.tag == "property":
            last_prop_idx = i
    if last_prop_idx >= 0:
        sym.children.insert(last_prop_idx + 1, new_prop)
    else:
        sym.children.append(new_prop)
    return None


def set_symbol_property(
    file_path: str, reference: str, property_name: str, value: str, unit: int | None = None
) -> dict:
    """Set a property on a placed symbol, looked up by reference.

    For multi-unit parts, the change applies to every placed unit unless
    `unit` is given (KiCad keeps Value/Footprint in sync across units).
    Renaming the Reference always applies to all units, on other sheets too, so
    the part isn't split into two designators. In a sheet that is used more
    than once only the use with this reference is renamed; every other property
    is shared by all uses.

    Returns {updated: True, old_value, units} or {updated: False, error}.
    """
    if property_name == "Reference":
        return rename_reference(file_path, reference, value)
    return _set_shared_property(file_path, reference, property_name, value, unit)


@edits(SCHEMATIC)
def _set_shared_property(
    file_path: str, reference: str, property_name: str, value: str, unit: int | None
) -> dict:
    root = _load(file_path)
    targets = SheetReferences(file_path, root).find(reference)
    if not targets:
        return {"updated": False, "error": f"No symbol with reference {reference!r}"}
    if unit is not None:
        try:
            targets = [_select_unit(targets, reference, unit)]
        except ValueError as e:
            return {"updated": False, "error": str(e),
                    "units": sorted(_symbol_unit(m) for m in targets)}

    previous = [_set_property_on_node(target, property_name, value) for target in targets]
    write_file(file_path, root)
    return {
        "updated": True,
        "old_value": next((old for old in previous if old is not None), None),
        "units": sorted(_symbol_unit(t) for t in targets),
    }


@edits(SCHEMATIC)
def set_lib_symbol_property(
    file_path: str, lib_id: str, property_name: str, value: str
) -> dict:
    """Set a property on a lib_symbols definition (the default for new instances)."""
    root = _load(file_path)
    if root.find("lib_symbols") is None:
        return {"updated": False, "error": "no lib_symbols section"}

    lib_sym = _find_lib_symbol(root, lib_id)
    if lib_sym is None:
        return {"updated": False, "error": f"lib_symbol {lib_id!r} not found"}

    old = _set_property_on_node(lib_sym, property_name, value)
    write_file(file_path, root)
    return {"updated": True, "old_value": old}


def list_symbols(file_path: str) -> list[dict]:
    """Return a thin listing of all placed symbols with key fields only."""
    data = read_schematic(file_path)
    return [
        {
            "reference": s.reference,
            "value": s.value,
            "lib_id": s.lib_id,
            "footprint": s.footprint,
            "x": s.position.x,
            "y": s.position.y,
            "rotation": s.rotation,
            "mirror": s.mirror,
            "unit": s.unit,
            "uuid": s.uuid,
            **({"references": s.references} if s.references else {}),
        }
        for s in data.symbols
    ]


@edits(SCHEMATIC)
def delete_lib_symbol(file_path: str, lib_id: str) -> dict:
    """Delete a lib_symbol definition if no instances reference it."""
    root = _load(file_path)

    for sym in root.find_all("symbol"):
        if _symbol_lib_key(sym) == lib_id:
            return {"deleted": False, "reason": "still in use"}

    lib_sym = _find_lib_symbol(root, lib_id)
    if lib_sym is None:
        return {"deleted": False, "reason": "not found"}

    root.find("lib_symbols").remove_child(lib_sym)
    write_file(file_path, root)
    return {"deleted": True, "lib_id": lib_id}


@edits(SCHEMATIC)
def cleanup_lib_symbols(file_path: str) -> list[str]:
    """Remove all orphaned lib_symbol definitions with no matching instances.

    Returns list of lib_ids that were removed.
    """
    root = _load(file_path)

    used_lib_ids = {_symbol_lib_key(sym) for sym in root.find_all("symbol")}

    lib_symbols = root.find("lib_symbols")
    if not lib_symbols:
        return []

    removed: list[str] = []
    for child in list(lib_symbols.children):
        if isinstance(child, SexpList) and child.tag == "symbol":
            if len(child.children) >= 2:
                child_id = str(child.children[1])
                if child_id not in used_lib_ids:
                    lib_symbols.remove_child(child)
                    removed.append(child_id)

    if removed:
        write_file(file_path, root)

    return removed


# ── Pin position lookup ─────────────────────────────────────────────────────


def get_pin_positions(
    file_path: str, reference: str, unit: int | None = None
) -> list[dict]:
    """Get actual pin endpoint positions for a component in schematic coordinates.

    Reads each placed unit's position, rotation and mirroring, looks up pin
    offsets from the lib_symbols definition, and applies the transform.
    For multi-unit parts every placed unit is included unless `unit` is given.

    Returns list of {pin_number, pin_name, unit, x, y} in schematic coordinates.
    """
    root = _load(file_path)

    result: list[dict] = []
    for sym in SheetReferences(file_path, root).find(reference):
        sym_unit = _symbol_unit(sym)
        if unit is not None and sym_unit != unit:
            continue
        lib_id = _symbol_lib_key(sym)
        if not lib_id:
            continue

        comp_x, comp_y, comp_rot = _read_at(sym)
        mirror = _symbol_mirror(sym)
        lib_pins = _get_lib_symbol_pins(root, lib_id, sym_unit, _symbol_body_style(sym))

        for pin in lib_pins:
            sx, sy = _transform_pin_to_schematic(
                comp_x, comp_y, comp_rot, pin["x"], pin["y"], mirror
            )
            result.append({
                "pin_number": pin["pin_number"],
                "pin_name": pin["pin_name"],
                "unit": sym_unit,
                "x": sx,
                "y": sy,
            })
    return result


@edits(SCHEMATIC)
def modify_lib_symbol_pin(
    file_path: str, lib_id: str, pin_number: str, pin_type: str
) -> bool:
    """Modify a pin's electrical type in the schematic's lib_symbols section.

    Valid pin_type values are listed in PIN_TYPES. Every pin with the given
    number is changed (a number can appear in several body styles).

    Returns True if the pin was found and modified. Raises ValueError for an
    invalid pin_type.
    """
    if pin_type not in PIN_TYPES:
        raise ValueError(
            f"Invalid pin type {pin_type!r}; valid types: {', '.join(sorted(PIN_TYPES))}."
        )

    root = _load(file_path)
    lib_sym = _find_lib_symbol(root, lib_id)
    if lib_sym is None:
        return False

    changed = False
    for sub in lib_sym.find_all("symbol"):
        for pin in sub.find_all("pin"):
            number_node = pin.find("number")
            if number_node and len(number_node.children) >= 2:
                if str(number_node.children[1]) == pin_number and len(pin.children) >= 2:
                    # Pin structure: (pin <type> <shape> (at ...) ...)
                    pin.children[1] = pin_type
                    changed = True

    if changed:
        write_file(file_path, root)
    return changed


# ── Batch operations ────────────────────────────────────────────────────────


@edits(SCHEMATIC)
def add_labels_batch(
    file_path: str,
    labels: list[dict],
    snap: bool = True,
) -> list[str]:
    """Add multiple labels in a single file read/write cycle.

    Each label dict should have: name, x, y, and optionally rotation.
    Returns list of UUIDs.
    """
    root = _load(file_path)

    uuids: list[str] = []
    for i, lbl in enumerate(labels):
        node = _label_node(
            validate.field(lbl, "name", f"labels[{i}]"),
            *_item_position(lbl, f"labels[{i}]", snap), lbl.get("rotation", 0),
        )
        _insert_item(root, node)
        uuids.append(str(node.find("uuid").children[1]))

    write_file(file_path, root)
    return uuids


@edits(SCHEMATIC)
def delete_items(file_path: str, target_uuids: list[str]) -> dict:
    """Delete schematic elements by UUID in a single file read/write cycle.

    Junctions that no longer join three things go too, and the straight wire
    they had split becomes one segment again. Deleting a junction disconnects
    what it joined: wires that go straight through become one again.

    Returns {found: [one bool per uuid]}, plus "junctions_removed" and
    "open_ends" (wire ends left touching nothing) if there are any.
    """
    root = _load(file_path)
    pins = _all_pins(root)
    found = dict.fromkeys(target_uuids, False)
    removed: list[SexpList] = []

    def search(parent: SexpList) -> None:
        for child in list(parent.children):
            if isinstance(child, SexpList):
                child_uuid = node_uuid(child)
                if child_uuid and child_uuid in found:
                    parent.remove_child(child)
                    removed.append(child)
                    found[child_uuid] = True
                else:
                    search(child)

    search(root)
    if not removed:
        return {"found": [False] * len(target_uuids)}

    gone = {id(node) for node in removed}
    points = [p.point for p in pins if id(p.owner) in gone]
    crossings: list[wiring.Key] = []
    for node in removed:
        at = wiring.node_key(node.find("at"))
        if node.tag in ("wire", "bus") and node.find("pts") is not None:
            points += [wiring.node_key(xy) for xy in node.find("pts").find_all("xy")]
        elif node.tag == "pin" and at is not None:  # a sheet's
            points.append(at)
        elif node.tag == "junction" and at is not None:
            crossings.append(at)

    wires = _open_wiring(root)
    for point in crossings:
        wires.merge_at(point)
    wires.tidy(points)
    write_file(file_path, root)
    return {"found": [found[u] for u in target_uuids],
            **_wiring_report(wires, points + crossings)}


def delete_many(file_path: str, target_uuids: list[str]) -> list[bool]:
    """Delete elements, see delete_items. Returns whether each UUID was found."""
    return delete_items(file_path, target_uuids)["found"]


def delete_by_uuid(file_path: str, target_uuid: str) -> bool:
    """Delete any schematic element by UUID. Returns True if found and deleted."""
    return delete_many(file_path, [target_uuid])[0]
