"""Adding sheets to a hierarchical schematic."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import guard, validate
from .design_edits import number_symbols, open_designs
from .guard import SCHEMATIC
from .hierarchy import (
    Design,
    find_designs,
    get_property,
    load_design_tree,
    node_uuid,
    real,
    sheet_name,
)
from .schematic import _connect_symbols, _insert_item, _make_empty_schematic, _snap
from .sexp_parser import QuotedString, SexpList, escape_sexp_string as esc, parse, write_file
from .sheet_items import check_shape, hierarchical_label_node

_GRID = 1.27
_PIN_STEP = 2.54
# Side of the sheet to the pin's angle and justification, as KiCad writes them
_SIDES = {"left": (180, "left"), "right": (0, "right"), "top": (90, "right"), "bottom": (270, "left")}
_FONT = "(font (size 1.27 1.27))"


@dataclass(frozen=True)
class _Pin:
    name: str
    shape: str
    side: str
    offset: float | None  # mm from the top or left corner; None: next free place


def _read_pins(pins: list[dict]) -> list[_Pin]:
    result = []
    for i, item in enumerate(pins):
        name = str(validate.field(item, "name", f"pins[{i}]"))
        side = item.get("side", "left")
        if not name:
            raise ValueError(f"pins[{i}] needs a name.")
        if side not in _SIDES:
            raise ValueError(f"pins[{i}]: side must be left, right, top or bottom, not {side!r}.")
        offset = item.get("offset")
        if offset is not None:
            offset = _snap(offset, True, f"pins[{i}] offset")
        result.append(_Pin(name, check_shape(item.get("shape", "input")), side, offset))
    return result


def _pin_offset(at: SexpList, x: float, y: float, side: str) -> float:
    return round(float(at.children[2]) - y if side in ("left", "right")
                 else float(at.children[1]) - x, 4)


def _add_pins(sheet: SexpList, pins: list[_Pin]) -> list[dict]:
    """Add pins to a sheet symbol. Returns [{name, uuid, x, y}]."""
    x, y = (float(v) for v in sheet.find("at").children[1:3])
    width, height = (float(v) for v in sheet.find("size").children[1:3])
    names = {str(p.children[1]) for p in sheet.find_all("pin")}
    used: dict[str, set[float]] = {side: set() for side in _SIDES}
    angles = {angle: side for side, (angle, _) in _SIDES.items()}
    for pin in sheet.find_all("pin"):
        at = pin.find("at")
        side = angles.get(int(at.children[3]) % 360) if len(at.children) > 3 else None
        if side:
            used[side].add(_pin_offset(at, x, y, side))

    placed = []
    for pin in pins:
        if pin.name in names:
            raise ValueError(f"The sheet already has a pin named {pin.name!r}.")
        names.add(pin.name)
        length = height if pin.side in ("left", "right") else width
        offset = pin.offset
        if offset is None:
            # Names of pins at the top run down, clear of the first one at the side
            offset = _PIN_STEP * (1 if pin.side in ("left", "right") else 2)
            while offset in used[pin.side]:
                offset = round(offset + _PIN_STEP, 4)
        if not 0 < offset < length:
            raise ValueError(
                f"Pin {pin.name!r} would be {offset} mm along a side of {length} mm; "
                "make the sheet larger or give another offset."
            )
        if offset in used[pin.side]:
            raise ValueError(f"Pin {pin.name!r} is on top of another pin of the {pin.side} side.")
        used[pin.side].add(offset)
        px = {"left": x, "right": x + width}.get(pin.side, x + offset)
        py = {"top": y, "bottom": y + height}.get(pin.side, y + offset)
        angle, justify = _SIDES[pin.side]
        node = parse(
            f'(pin "{esc(pin.name)}" {pin.shape} (at {round(px, 4)} {round(py, 4)} {angle}) '
            f'(effects {_FONT} (justify {justify})) (uuid "{uuid.uuid4()}"))'
        )
        index = next((i for i, c in enumerate(sheet.children)
                      if isinstance(c, SexpList) and c.tag == "instances"), len(sheet.children))
        sheet.children.insert(index, node)
        placed.append({"name": pin.name, "uuid": node_uuid(node),
                       "x": round(px, 4), "y": round(py, 4)})
    return placed


def _hierarchical_labels(root: SexpList) -> dict[str, str]:
    """Name to shape of a schematic's hierarchical labels."""
    return {str(lbl.children[1]): str(lbl.find_value("shape") or "input")
            for lbl in root.find_all("hierarchical_label")}


def _match(sheet: SexpList, child: SexpList) -> dict:
    """Sheet pins and hierarchical labels that lack their counterpart."""
    pins = {str(p.children[1]) for p in sheet.find_all("pin")}
    labels = set(_hierarchical_labels(child))
    found = {"pins_without_label": sorted(pins - labels), "labels_without_pin": sorted(labels - pins)}
    return {name: values for name, values in found.items() if values}


def _pins_from_labels(root: SexpList) -> list[_Pin]:
    """Pins for a file's hierarchical labels, inputs on the left and the rest on the right."""
    return [_Pin(name, shape, "left" if shape == "input" else "right", None)
            for name, shape in _hierarchical_labels(root).items()]


def _new_child(pins: list[_Pin]) -> SexpList:
    """An empty sheet file with a hierarchical label for every pin."""
    root = _make_empty_schematic()
    root.remove_child(root.find("sheet_instances"))  # only a root schematic has it
    rows = {"left": 0, "right": 0}
    for pin in pins:
        side = "right" if pin.side == "right" else "left"
        x = 254.0 if side == "right" else 38.1
        root.append(hierarchical_label_node(
            pin.name, x, round(38.1 + 5.08 * rows[side], 4), 0 if side == "right" else 180, pin.shape))
        rows[side] += 1
    return root


def _sheets_with_uses(design: Design) -> Iterator[tuple[str, SexpList, str, str]]:
    """(file, sheet symbol, path of the sheet holding it, project) for every use."""
    for use in design.uses:
        for sheet in design.trees[use.file].find_all("sheet"):
            yield use.file, sheet, use.path, design.project


def _add_missing_pages(design: Design, changed: set[str]) -> None:
    """Give every sheet that lacks one for some use a page number."""
    def pages(sheet: SexpList) -> dict[str, str]:
        instances = sheet.find("instances") or SexpList()
        return {str(path.children[1]): str(path.find_value("page"))
                for project in instances.find_all("project") for path in project.find_all("path")}

    used = {"1"} | {
        page for _, sheet, path, _ in _sheets_with_uses(design)
        for page in [pages(sheet).get(path)] if page
    }
    number = 2
    for file, sheet, path, project in _sheets_with_uses(design):
        if path in pages(sheet):
            continue
        while str(number) in used:
            number += 1
        used.add(str(number))
        instances = sheet.find("instances")
        if instances is None:
            instances = SexpList(["instances"])
            sheet.append(instances)
        block = next((p for p in instances.find_all("project")
                      if str(p.children[1]) == project), None)
        if block is None:
            block = SexpList(["project", QuotedString(project)])
            instances.append(block)
        block.append(parse(f'(path "{esc(path)}" (page "{number}"))'))
        changed.add(file)


def add_sheet(
    file_path: str, name: str, sheet_file: str, x: float, y: float,
    width: float = 25.4, height: float | None = None, pins: list[dict] | None = None,
) -> dict:
    """Add a sheet symbol for another schematic file, creating the file if needed.

    Symbols already in that file, and in sheets below it, get a reference for
    this use: their own if it is free in the design, else the next free number.

    Args:
        sheet_file: Path of the .kicad_sch, relative to file_path's folder.
        height: Default: as much as the pins need, at least 12.7 mm.
        pins: Dicts with name and optionally shape (as for a hierarchical
            label, default "input"), side ("left", default, "right", "top" or
            "bottom") and offset (mm from the top or left corner, default the
            next free place). Default: one per hierarchical label of an
            existing file. A file created here gets a hierarchical label for
            each pin.

    Returns {uuid, file, created_file, pins: [{name, uuid, x, y}]}, plus
    "references" ({prefix: [new references]}), "pins_without_label" and
    "labels_without_pin" if there are any.
    """
    guard.check_path(file_path, SCHEMATIC)
    if not name:
        raise ValueError("A sheet needs a name.")
    if Path(sheet_file).is_absolute():
        raise ValueError("sheet_file must be relative to the schematic's folder.")
    child_path = Path(real(file_path)).parent / sheet_file
    guard.check_path(child_path, SCHEMATIC, create=True)
    x, y = _snap(x, True, "x"), _snap(y, True, "y")
    wanted = _read_pins(pins or [])

    with open_designs(file_path, "add_sheet", also=str(child_path)) as opened:
        child_file = real(child_path)
        root = opened.designs[0].trees[opened.file]
        if name in {sheet_name(s) for s in root.find_all("sheet")}:
            raise ValueError(f"The schematic already has a sheet named {name!r}.")
        created = not child_path.exists()
        below = load_design_tree(child_file)
        if not created and child_file not in below.trees:
            raise ValueError(f"{child_path} is not a readable schematic.")
        above = {use.file for design in opened.designs for use in design.uses
                 if any(u.path.startswith(use.path) for u in design.uses_of(opened.file))}
        if above & {child_file, *below.trees}:
            raise ValueError(f"{sheet_file} contains {Path(file_path).name}: a sheet can't "
                             "contain itself.")
        child = _new_child(wanted) if created else below.trees[child_file]
        if pins is None and not created:
            wanted = _pins_from_labels(child)

        sheet = _sheet_node(name, sheet_file, x, y, width, height, wanted)
        placed = _add_pins(sheet, wanted)
        _insert_item(root, sheet)
        wires = _connect_symbols(root, [sheet])

        references: dict[str, list[str]] = {}
        changed = {opened.file} | ({child_file} if created else set())
        trees = {**below.trees, child_file: child, opened.file: root}
        for i, design in enumerate(find_designs(file_path, root, trees)):
            _add_missing_pages(design, changed)
            number_symbols(design, {child_file, *below.trees}, references, changed,
                           main=i == 0, only_missing=True)
            trees.update(design.trees)
        references = {p: refs for p, refs in references.items() if not p.startswith("#")}
        # The parent last: until it is written, nothing refers to the new sheet
        for path in sorted(changed, key=lambda p: p == opened.file):
            write_file(path, trees[path])
        return {
            "uuid": node_uuid(sheet), "file": child_file, "created_file": created, "pins": placed,
            **({"references": references} if references else {}), **_match(sheet, child), **wires,
        }


def _sheet_node(
    name: str, sheet_file: str, x: float, y: float, width: float, height: float | None,
    pins: list[_Pin],
) -> SexpList:
    if height is None:
        rows = max(sum(p.side == side for p in pins) for side in ("left", "right"))
        lowest = max((p.offset or 0 for p in pins if p.side in ("left", "right")), default=0)
        height = max(12.7, _PIN_STEP * (rows + 1), lowest + _PIN_STEP)
    width = _snap(validate.size(width, "width"), True)
    height = _snap(validate.size(height, "height"), True)
    if min(width, height) < _GRID:
        raise ValueError("A sheet must be at least 1.27 mm wide and high.")
    # KiCad's own placement of the two texts, above and below the frame
    return parse(
        f"(sheet (at {x} {y}) (size {width} {height}) (fields_autoplaced yes) "
        f"(stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0.0000)) "
        f'(uuid "{uuid.uuid4()}") '
        f'(property "Sheetname" "{esc(name)}" (at {x} {round(y - 0.7116, 4)} 0) '
        f"(effects {_FONT} (justify left bottom))) "
        f'(property "Sheetfile" "{esc(Path(sheet_file).as_posix())}" '
        f"(at {x} {round(y + height + 0.5846, 4)} 0) (effects {_FONT} (justify left top))))"
    )


def add_sheet_pins(file_path: str, sheet: str, pins: list[dict] | None = None) -> dict:
    """Add pins to a sheet symbol, given by its name or UUID.

    Args:
        pins: As for add_sheet. Default: one for every hierarchical label of the
            sheet's file that has no pin yet.

    Returns {pins: [{name, uuid, x, y}]}, plus "pins_without_label" and
    "labels_without_pin" if there are any.
    """
    with open_designs(file_path, "add_sheet_pins") as opened:
        design = opened.designs[0]
        root = design.trees[opened.file]
        found = [s for s in root.find_all("sheet") if sheet in (sheet_name(s), node_uuid(s))]
        if not found:
            names = [sheet_name(s) for s in root.find_all("sheet")]
            raise ValueError(f"No sheet {sheet!r}; the schematic has {names}.")
        child = design.trees.get(
            real(Path(opened.file).parent / get_property(found[0], "Sheetfile")))
        if pins is None:
            existing = {str(p.children[1]) for p in found[0].find_all("pin")}
            wanted = [p for p in _pins_from_labels(child or SexpList()) if p.name not in existing]
        else:
            wanted = _read_pins(pins)
        placed = _add_pins(found[0], wanted)
        wires = _connect_symbols(root, [found[0]])
        if placed:
            opened.changed.add(opened.file)
            opened.save()
        return {"pins": placed, **(_match(found[0], child) if child is not None else {}), **wires}
