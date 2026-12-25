"""Which net something is on, and which pins are open, as kicad-cli sees it."""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from pathlib import Path

from . import cli, validate, wiring
from .autowire import find_pin
from .hierarchy import Design, SheetReferences, SheetUse, find_designs, set_reference_at
from .netlist import Netlist, Pin, natural_key
from .schematic import _all_pins, _get_or_create_lib_symbols, _load, _symbol_pins
from .sexp_parser import SexpList, parse, write_file

_PROBE_LIB = "kicad_mcp:probe"
_PROBE_REF = "ZZPROBE"
_UNCONNECTED = "unconnected-("


def _describe(name: str, pins: list[Pin]) -> dict:
    """A net as {net, pins}; net is None if KiCad only calls it unconnected."""
    return {
        "net": None if name.startswith(_UNCONNECTED) else name,
        "pins": [{"ref": p.ref, "pin": p.pin, **({"function": p.function} if p.function else {})}
                 for p in sorted(pins, key=lambda p: (natural_key(p.ref), natural_key(p.pin)))],
    }


def net_of_pin(file_path: str, reference: str, pin: str) -> dict:
    """The net a pin is on: {net, pins}, with net None if it is not connected."""
    root = _load(file_path)
    references = SheetReferences(file_path, root)
    number = find_pin(root, _all_pins(root), references, reference, pin).number
    for name, pins in cli.load_netlist(references.designs[0].root_file).nets.items():
        if any((p.ref, p.pin) == (reference, number) for p in pins):
            return _describe(name, pins)
    raise ValueError(f"KiCad's netlist has no pin {number} of {reference}. Power symbols and "
                     "parts not annotated or excluded from it have no entry; ask by position.")


# ── By position ─────────────────────────────────────────────────────────────


def _probe_points(root: SexpList, point: wiring.Key) -> list[wiring.Key]:
    """Where a probing pin connects to each thing at a point.

    A pin only connects to the end of a wire, so for a wire that passes
    through the point that is one of its ends.
    """
    wires = wiring.Wiring(root, {p.point: {id(p.owner)} for p in _all_pins(root)})
    probes = [seg.a for seg in wires.passing("wire", point)]
    if wires.things_at(point) > len(probes) + len(wires.passing("bus", point)):
        probes.append(point)
    return list(dict.fromkeys(probes))


def _add_probe(root: SexpList, point: wiring.Key, references: dict[SheetUse, str], project: str) -> None:
    at = wiring.position(point)
    effects = "(effects (font (size 1.27 1.27)))"
    sym = parse(
        f'(symbol (lib_id "{_PROBE_LIB}") (at {at["x"]} {at["y"]} 0) (unit 1) '
        '(exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no) '
        f'(uuid "{uuid.uuid4()}") '
        f'(property "Reference" "{_PROBE_REF}" (at 0 0 0) {effects}) '
        f'(property "Value" "probe" (at 0 0 0) {effects}) (pin "1" (uuid "{uuid.uuid4()}")))'
    )
    for use, reference in references.items():
        set_reference_at(sym, use.path, project, reference, 1)
    wiring.insert_item(root, sym)


def _probe_library_symbol() -> SexpList:
    effects = "(effects (font (size 1.27 1.27)))"
    return parse(
        f'(symbol "{_PROBE_LIB}" (exclude_from_sim no) (in_bom yes) (on_board yes) '
        f'(property "Reference" "{_PROBE_REF}" (at 0 0 0) {effects}) '
        f'(property "Value" "probe" (at 0 0 0) {effects}) '
        '(symbol "probe_1_1" (pin passive line (at 0 0 0) (length 0) '
        f'(name "~" {effects}) (number "1" {effects}))))'
    )


def _netlist_of_copy(design: Design, changed_file: str, root: SexpList) -> Netlist:
    """Netlist of a design with one file replaced, made from a temporary copy."""
    files = list(design.trees)
    base = os.path.commonpath([os.path.dirname(f) for f in files])
    with tempfile.TemporaryDirectory(prefix="kicad_mcp_") as tmp:
        for file in files:
            copy = Path(tmp) / os.path.relpath(file, base)
            copy.parent.mkdir(parents=True, exist_ok=True)
            if file == changed_file:
                write_file(str(copy), root)
            else:
                shutil.copyfile(file, copy)
        return cli.load_netlist(str(Path(tmp) / os.path.relpath(design.root_file, base)))


def net_at_point(file_path: str, x: float, y: float) -> dict:
    """The nets at a position, for each use of the sheet.

    Asks kicad-cli, by adding a probe part to a temporary copy of the design.

    Returns {nets: [{net, sheet, pins}]}. Two wires that cross without a
    junction give two nets. net is None if nothing names it and it has no pin
    or only one.
    """
    point = wiring.key(validate.coordinate(x, "x", validate.SCHEMATIC_LIMIT_MM),
                       validate.coordinate(y, "y", validate.SCHEMATIC_LIMIT_MM))
    root = _load(file_path)
    probes = _probe_points(root, point)
    if not probes:
        raise ValueError(f"No wire, pin or label at ({x}, {y}).")

    design = find_designs(file_path, root)[0]
    uses = design.uses_of(file_path)
    _get_or_create_lib_symbols(root).append(_probe_library_symbol())
    sheet_of: dict[str, str] = {}
    for i, probe in enumerate(probes):
        references = {use: f"{_PROBE_REF}{i * len(uses) + j + 1}" for j, use in enumerate(uses)}
        sheet_of |= {ref: use.name for use, ref in references.items()}
        _add_probe(root, probe, references, design.project)

    found: list[dict] = []
    for name, pins in _netlist_of_copy(design, uses[0].file, root).nets.items():
        probing = [p.ref for p in pins if p.ref in sheet_of]
        if not probing:
            continue
        net = _describe(name, [p for p in pins if p.ref not in sheet_of])
        if _PROBE_REF in name:  # named after the probe, for want of anything else
            net["net"] = None
        found += [{"sheet": sheet, **net} for sheet in dict.fromkeys(sheet_of[r] for r in probing)]
    return {"nets": sorted(found, key=lambda n: (n["sheet"], n["net"] or ""))}


# ── Open pins ───────────────────────────────────────────────────────────────


def _pin_places(design: Design) -> dict[tuple[str, str], dict]:
    """(reference, pin number) to where the pin is."""
    places: dict[tuple[str, str], dict] = {}
    for use, sym in design.symbols():
        reference = design.reference(sym, use)
        for pin in _symbol_pins(design.trees[use.file], sym):
            places.setdefault((reference, pin.number), {
                "sheet": use.name, "file": use.file, **wiring.position(pin.point),
            })
    return places


def unconnected_pins(file_path: str, whole_design: bool = True) -> dict:
    """Pins that connect to nothing, from kicad-cli's netlist.

    Args:
        whole_design: Include the pins on the design's other sheets.

    Returns {unconnected: [{ref, pin, function, type, sheet, file, x, y}],
    single_pin_nets: the same with net, for nets that have a name but only one
    pin}. Pins with a no-connect flag are left out.
    """
    root = _load(file_path)
    design = find_designs(file_path, root)[0]
    places = _pin_places(design)
    here = {use.file for use in design.uses_of(file_path)}
    result: dict[str, list[dict]] = {"unconnected": [], "single_pin_nets": []}
    for name, pins in cli.load_netlist(design.root_file).nets.items():
        if len(pins) != 1 or "no_connect" in pins[0].type.split("+"):
            continue
        pin = pins[0]
        place = places.get((pin.ref, pin.pin), {})
        if not whole_design and place.get("file") not in here:
            continue
        entry = {"ref": pin.ref, "pin": pin.pin, "function": pin.function, "type": pin.type, **place}
        if name.startswith(_UNCONNECTED):
            result["unconnected"].append(entry)
        else:
            result["single_pin_nets"].append({"net": name, **entry})
    for entries in result.values():
        entries.sort(key=lambda e: (natural_key(e["ref"]), natural_key(e["pin"])))
    return result
