"""Helpers for library tests: build small libraries and ask KiCad about them."""

import json
import os
import subprocess

from kicad_mcp import library
from kicad_mcp.sexp_parser import QuotedString, escape_sexp_string, format_sexp
from tests.conftest import KICAD_CLI

ROOT_UUID = "11111111-1111-1111-1111-111111111111"
FONT = "(effects (font (size 1.27 1.27)))"


def prop(name, value, at="0 0 0"):
    return f'(property "{name}" "{value}" (at {at}) {FONT})'


def symbol(name, *body):
    return f'(symbol "{name}" {" ".join(body)})'


def symbol_lib(*symbols):
    return (
        '(kicad_symbol_lib (version 20231120) (generator "test") (generator_version "8.0")\n'
        + "\n".join(symbols) + "\n)\n"
    )


def simple_symbol(name="Part", pins=1):
    """A symbol whose pin count tells libraries apart, also for KiCad's ERC."""
    pin_text = " ".join(
        f'(pin passive line (at {-5.08} {-2.54 * i} 0) (length 2.54) '
        f'(name "P{i}" {FONT}) (number "{i + 1}" {FONT}))'
        for i in range(pins)
    )
    return symbol(name, prop("Reference", "U"), prop("Value", name),
                  symbol(f"{name}_1_1", pin_text))


def table(kind, *rows):
    tag = "sym_lib_table" if kind == "symbol" else "fp_lib_table"
    return f"({tag} (version 7)\n" + "\n".join(rows) + "\n)\n"


def row(name, uri, type_="KiCad", extra=""):
    uri = uri.replace("\\", "/")  # as KiCad writes Windows paths
    return (f'(lib (name "{name}")(type "{type_}")(uri "{uri}")(options "")'
            f'(descr "about {name}"){extra})')


def library_symbol_issues(project, lib_ids, load_from=None):
    """What KiCad's ERC says about our copies of library symbols.

    Embeds load_symbol()'s result in a schematic. KiCad then resolves each
    library through its own tables, flattens the symbol itself and reports
    any difference.
    """
    embedded, placed = [], []
    for i, lib_id in enumerate(lib_ids):
        lib_name, name = lib_id.split(":", 1)
        node = library.load_symbol(lib_name, name, load_from or project)
        assert node is not None, lib_id
        node.children[1] = QuotedString(lib_id)
        embedded.append(format_sexp(node))
        placed.append(
            f'(symbol (lib_id "{escape_sexp_string(lib_id)}") (at {50.8 + 25.4 * i} 50.8 0) '
            f'(unit 1) (uuid "22222222-2222-2222-2222-{i:012d}") '
            f'(property "Reference" "U{i + 1}" (at 0 0 0)) (property "Value" "x" (at 0 0 0)) '
            f'(instances (project "t" (path "/{ROOT_UUID}" (reference "U{i + 1}") (unit 1)))))'
        )
    sch = project / "t.kicad_sch"
    sch.write_text(
        '(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0") '
        f'(uuid "{ROOT_UUID}") (paper "A4") (lib_symbols {" ".join(embedded)}) '
        f'{" ".join(placed)} (sheet_instances (path "/" (page "1"))))', encoding="utf-8",
    )
    (project / "t.kicad_pro").write_text("{}")
    report = project / "erc.json"
    subprocess.run(
        [KICAD_CLI, "sch", "erc", str(sch), "--severity-all", "--format", "json",
         "-o", str(report)],
        check=True, capture_output=True, env=dict(os.environ),
    )
    return [
        v["description"]
        for sheet in json.loads(report.read_text())["sheets"] for v in sheet["violations"]
        if v["type"].startswith("lib_symbol")
    ]
