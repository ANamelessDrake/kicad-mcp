"""Schematics built for tests, and what KiCad makes of them."""

from __future__ import annotations

import uuid
from pathlib import Path

from kicad_mcp import cli, schematic
from kicad_mcp.sexp_parser import parse, write_file

ROOT_UUID = "11111111-0000-4000-8000-000000000000"
LEFT_UUID = "22222222-0000-4000-8000-00000000000a"
RIGHT_UUID = "22222222-0000-4000-8000-00000000000b"
SUB_UUID = "33333333-0000-4000-8000-000000000000"

# One pin exactly at the symbol's origin, so positions are easy to read
POINT_PART = "T:P"
# Two pins 5.08 mm left and right of the origin
BAR_PART = "T:BAR"


def add_test_parts(path: str) -> None:
    schematic.add_lib_symbol(path, POINT_PART, [{"number": "1", "x": 0, "y": 0}],
                             properties={"Reference": "P"})
    schematic.add_lib_symbol(
        path, BAR_PART,
        [{"number": "1", "x": -5.08, "y": 0}, {"number": "2", "x": 5.08, "y": 0, "rotation": 180}],
        properties={"Reference": "B"},
    )


def place(path: str, reference: str, x: float, y: float, part: str = POINT_PART, **kwargs) -> dict:
    return schematic.place_symbols(
        path, [{"lib_id": part, "reference": reference, "x": x, "y": y, **kwargs}]
    )


def nets(path: str | Path) -> list[set[str]]:
    """Connected groups of pins as "REF.PIN", from kicad-cli's netlist; no single pins."""
    found = [{f"{p.ref}.{p.pin}" for p in pins}
             for pins in cli.load_netlist(str(path)).nets.values()]
    return sorted((n for n in found if len(n) > 1), key=sorted)


def sheet_sexp(sheet_uuid: str, name: str, y: float, page: str, pin: str = "IN") -> str:
    return (
        f'(sheet (at 101.6 {y}) (size 25.4 12.7) (stroke (width 0.1524) (type solid)) '
        f'(fill (color 0 0 0 0)) (uuid "{sheet_uuid}") '
        f'(property "Sheetname" "{name}" (at 101.6 {y} 0) (effects (font (size 1.27 1.27)))) '
        f'(property "Sheetfile" "sub.kicad_sch" (at 101.6 {y + 12.7} 0) '
        '(effects (font (size 1.27 1.27)))) '
        f'(pin "{pin}" input (at 101.6 {y + 5.08} 180) (effects (font (size 1.27 1.27))) '
        f'(uuid "{uuid.uuid4()}")) '
        f'(instances (project "design" (path "/{ROOT_UUID}" (page "{page}")))))'
    )


def make_design(folder: Path, sub_folder: str = ".") -> tuple[str, str]:
    """A project whose root uses one sheet, with a hierarchical label IN, twice."""
    root, sub = folder / "design.kicad_sch", folder / sub_folder / "sub.kicad_sch"
    sub.parent.mkdir(exist_ok=True)
    (folder / "design.kicad_pro").write_text("{}\n")
    header = '(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0") '
    sheets = (sheet_sexp(LEFT_UUID, "left", 50.8, "2") + sheet_sexp(RIGHT_UUID, "right", 76.2, "3"))
    sheets = sheets.replace("sub.kicad_sch", f"{sub_folder}/sub.kicad_sch".removeprefix("./"))
    write_file(str(root), parse(
        f'{header} (uuid "{ROOT_UUID}") (paper "A4") (lib_symbols) {sheets} '
        '(sheet_instances (path "/" (page "1"))))'))
    write_file(str(sub), parse(
        f'{header} (uuid "{SUB_UUID}") (paper "A4") (lib_symbols) '
        '(hierarchical_label "IN" (shape input) (at 50.8 50.8 180) '
        f'(effects (font (size 1.27 1.27)) (justify right)) (uuid "{uuid.uuid4()}")))'))
    add_test_parts(str(root))
    add_test_parts(str(sub))
    return str(root), str(sub)
