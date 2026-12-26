"""Tests for library search, derived symbols and symbol/footprint details."""

import os
import subprocess
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kicad_mcp import geometry, libinfo, library
from kicad_mcp.sexp_parser import format_sexp
from tests.conftest import KICAD_CLI, needs_footprint_libs, needs_kicad_cli, needs_symbol_libs
from tests.library_helpers import (
    FONT, library_symbol_issues, prop, row, simple_symbol, symbol, symbol_lib, table,
)


@pytest.fixture(autouse=True)
def no_user_tables(tmp_path_factory, monkeypatch):
    """Don't let the tables of whoever runs the tests affect results."""
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))


@pytest.fixture
def libs(tmp_path, monkeypatch):
    """Point both installed directories at small libraries."""
    symbols, footprints = tmp_path / "symbols", tmp_path / "footprints"
    symbols.mkdir()
    (symbols / "Parts.kicad_sym").write_text(symbol_lib(
        symbol("LM1", prop("Description", "Dual opamp"), prop("ki_keywords", "rail SOT-23")),
        symbol("LM1A", '(extends "LM1")', prop("Description", "")),
        symbol("XLM1", prop("ki_description", "old style")),
        symbol("Opamp", prop("Description", "Generic")),
    ))
    smd = footprints / "Resistor_SMD.pretty"
    smd.mkdir(parents=True)
    for name in ("R_0201_0603Metric", "R_0603_1608Metric", "R_0603_1608Metric_Pad1_HandSolder",
                 "R_10603"):
        (smd / f"{name}.kicad_mod").write_text(
            f'(footprint "{name}" (layer "F.Cu") (descr "Thick \\"film\\"") (tags resistor))')
    monkeypatch.setenv("KICAD_SYMBOL_DIR", str(symbols))
    monkeypatch.setenv("KICAD_FOOTPRINT_DIR", str(footprints))
    return tmp_path


# ── Search ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("query, expected", [
    ("lm1", ["Parts:LM1", "Parts:LM1A", "Parts:XLM1"]),  # exact, prefix, contained
    ("opamp", ["Parts:Opamp", "Parts:LM1", "Parts:LM1A"]),  # name before description
    ("SOT-23 dual", ["Parts:LM1", "Parts:LM1A"]),  # any order; derived inherits text
    ("dual missing", []),
    ("style old", ["Parts:XLM1"]),
    ("parts:lm1", ["Parts:LM1", "Parts:LM1A"]),
])
def test_symbol_search(libs, query, expected):
    assert library.list_library_symbols(query) == expected


@pytest.mark.parametrize("query, expected", [
    ("resistor 0603", ["R_0603_1608Metric", "R_0603_1608Metric_Pad1_HandSolder",
                       "R_0201_0603Metric", "R_10603"]),
    ("R_0603 metric", ["R_0603_1608Metric", "R_0603_1608Metric_Pad1_HandSolder"]),
    ("film handsolder", ["R_0603_1608Metric_Pad1_HandSolder"]),
])
def test_footprint_search(libs, query, expected):
    assert library.list_library_footprints(query) == [f"Resistor_SMD:{n}" for n in expected]


def test_limit_and_total(libs):
    found = library.search_library("footprint", "0603", limit=3)
    assert (len(found["results"]), found["total"], found["truncated"]) == (3, 4, True)
    found = library.search_library("footprint", "0603", limit=4)
    assert (len(found["results"]), found["total"], found["truncated"]) == (4, 4, False)
    with pytest.raises(ValueError, match="limit"):
        library.search_library("footprint", "0603", limit=0)


def test_search_sees_edited_files(libs):
    path = libs / "footprints" / "Resistor_SMD.pretty" / "R_10603.kicad_mod"
    assert library.list_library_footprints("melf") == []
    path.write_text('(footprint "R_10603" (layer "F.Cu") (descr "MELF resistor"))')
    assert library.list_library_footprints("melf") == ["Resistor_SMD:R_10603"]


@needs_footprint_libs
def test_stock_search_reports_what_the_limit_cut():
    found = library.search_library("footprint", "smd")
    assert len(found["results"]) == 100 and found["truncated"] and found["total"] > 1000


# ── Derived symbols ─────────────────────────────────────────────────────────

CHAIN = symbol_lib(
    symbol(
        "Base", prop("Reference", "U"), prop("Value", "Base"),
        prop("Footprint", "Package_SO:SOIC-8", at="1 1 0"), prop("Datasheet", "http://base"),
        prop("Description", "Base text"), prop("Vendor", "BaseCo"), prop("Extra", "E"),
        prop("ki_keywords", "basekw"), prop("ki_fp_filters", "SOIC* DIP*"),
        symbol("Base_1_1", f'(pin input line (at -5.08 0 0) (length 2.54) (name "A" {FONT}) '
                           f'(number "1" {FONT}))'),
    ),
    symbol("Mid", '(extends "Base")', prop("Reference", "U"), prop("Value", "Mid"),
           prop("Footprint", ""), prop("Datasheet", "http://mid"), prop("Description", ""),
           prop("Vendor", ""), prop("MidOnly", "m"), prop("ki_keywords", "midkw")),
    symbol("Leaf", '(extends "Mid")', prop("Reference", "U"), prop("Value", "Leaf"),
           prop("Footprint", ""), prop("Datasheet", ""), prop("Description", "Leaf text"),
           prop("LeafOnly", "l")),
)


@pytest.fixture
def chain(tmp_path):
    (tmp_path / "chain.kicad_sym").write_text(CHAIN)
    (tmp_path / "sym-lib-table").write_text(
        table("symbol", row("Chain", "${KIPRJMOD}/chain.kicad_sym")))
    return tmp_path


def test_multi_level_chain_is_flattened(chain):
    info = libinfo.symbol_info("Chain:Leaf", chain)
    assert info["value"] == "Leaf"
    assert info["footprint"] == "Package_SO:SOIC-8"  # empty in Leaf and Mid
    assert info["datasheet"] == "http://mid"
    assert info["description"] == "Leaf text"
    assert info["keywords"] == "midkw"
    assert info["footprint_filters"] == ["SOIC*", "DIP*"]
    # An empty user field does override, unlike the built-in ones
    assert info["other_properties"] == {
        "Vendor": "", "Extra": "E", "MidOnly": "m", "LeafOnly": "l"}
    assert [p["number"] for p in info["pins"]] == ["1"]
    leaf = library.load_symbol("Chain", "Leaf", chain)
    assert leaf.find("extends") is None
    assert [str(s.children[1]) for s in leaf.find_all("symbol")] == ["Leaf_1_1"]


@needs_kicad_cli
def test_kicad_flattens_chains_the_same_way(chain):
    assert library_symbol_issues(chain, ["Chain:Base", "Chain:Mid", "Chain:Leaf"]) == []


@needs_kicad_cli
@needs_symbol_libs
def test_kicad_flattens_stock_symbols_the_same_way(tmp_path):
    # THVD1450DR -> THVD1450D -> MAX481E is a two-level chain
    ids = ["Interface_UART:THVD1450DR", "Interface_UART:SP3481EN", "Relay:JQC-3FF-012-1Z",
           "Amplifier_Operational:LM358", "Transistor_BJT:MMBT2222A"]
    rows = [row(n, f"{library.symbol_dir()}/{n}.kicad_sym")
            for n in sorted({i.split(":")[0] for i in ids})]
    (tmp_path / "sym-lib-table").write_text(table("symbol", *rows))
    assert library_symbol_issues(tmp_path, ids) == []


@pytest.mark.parametrize("name, message", [("Loop", "extends itself"), ("Orphan", "not in its")])
def test_broken_chains_are_errors(libs, name, message):
    (libs / "symbols" / "Bad.kicad_sym").write_text(symbol_lib(
        symbol("Loop", '(extends "Pool")'), symbol("Pool", '(extends "Loop")'),
        symbol("Orphan", '(extends "Gone")'),
    ))
    assert "Bad:Loop" in library.list_library_symbols("loop")
    with pytest.raises(ValueError, match=message):
        library.load_symbol("Bad", name)


def test_large_libraries_are_not_kept_in_memory(libs):
    """Parsed trees take about 20 times the file size; a server must not hoard them."""
    text = symbol_lib(*(simple_symbol(f"S{i}", pins=20) for i in range(300)))
    for i in range(4):
        (libs / "symbols" / f"Big{i}.kicad_sym").write_text(text)
    tracemalloc.start()
    try:
        for i in range(4):
            assert library.load_symbol(f"Big{i}", "S299") is not None
        held, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert held < len(text)
    assert peak < 5 * len(text)


def test_threads_can_search_and_load_at_once(chain):
    """Tools run in worker threads and share the caches."""
    def work(i):
        # Edits invalidate cached entries while other threads read them
        os.utime(chain / "chain.kicad_sym", ns=(i, i))
        found = library.search_library("symbol", "chain:leaf", project_dir=chain)["results"]
        leaf = library.load_symbol("Chain", "Leaf", chain)
        text = format_sexp(leaf)
        leaf.children.clear()  # results must not be shared
        return found, text

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(work, range(1, 101)))
    assert all(r == results[0] for r in results)
    assert results[0][0] == ["Chain:Leaf"] and "LeafOnly" in results[0][1]


# ── Symbol details ──────────────────────────────────────────────────────────


def test_symbol_info_units_and_pins(libs):
    pin = ('(pin {0} line (at 1.27 -2.54 90) (length 2.54) {1} (name "{2}" ' + FONT + ') '
           '(number "{3}" ' + FONT + ') {4})')
    (libs / "symbols" / "Multi.kicad_sym").write_text(symbol_lib(symbol(
        "Gate", "(power)", prop("Reference", "U"),
        symbol("Gate_0_1", pin.format("power_in", "hide", "VCC", "8", "")),
        symbol("Gate_1_1", '(unit_name "Left")', pin.format("input", "", "A", "1", "")),
        symbol("Gate_2_1", pin.format("output", "(hide yes)", "B", "2",
                                      '(alternate "SDA" bidirectional line)')),
        symbol("Gate_2_2", pin.format("output", "", "B", "2", "")),
    )))
    summary = libinfo.symbol_info("Multi:Gate")["pins"][2]
    assert summary["alternate_count"] == 1 and "alternates" not in summary
    info = libinfo.symbol_info("Multi:Gate", include_alternates=True)
    common = {"x": 1.27, "y": -2.54, "rotation": 90}
    assert info["pins"] == [
        {"number": "8", "name": "VCC", "type": "power_in", "unit": 0, "hidden": True, **common},
        {"number": "1", "name": "A", "type": "input", "unit": 1, **common},
        {"number": "2", "name": "B", "type": "output", "unit": 2, "hidden": True,
         "alternates": ["SDA"], **common},
        {"number": "2", "name": "B", "type": "output", "unit": 2, "body_style": 2, **common},
    ]
    assert (info["unit_count"], info["unit_names"], info["pin_count"]) == (2, {1: "Left"}, 3)
    assert info["is_power"] is True


@needs_kicad_cli
@needs_symbol_libs
def test_symbol_pins_match_kicad_netlist(tmp_path):
    """Pin numbers, names and types agree with KiCad's netlist of the same part."""
    from kicad_mcp import schematic
    from kicad_mcp.sexp_parser import parse_file

    lib_id = "Amplifier_Operational:LM358"
    sch, net = tmp_path / "t.kicad_sch", tmp_path / "t.net"
    schematic.place_symbol(str(sch), lib_id, "U1", "LM358", "", 50.8, 50.8)
    subprocess.run([KICAD_CLI, "sch", "export", "netlist", str(sch), "-o", str(net)],
                   check=True, capture_output=True)
    pins = parse_file(str(net)).find("libparts").find("libpart").find("pins").find_all("pin")
    kicad = sorted(tuple(str(p.find_value(t)) for t in ("num", "name", "type")) for p in pins)
    ours = libinfo.symbol_info(lib_id)["pins"]
    assert sorted((p["number"], p["name"], p["type"]) for p in ours) == kicad
    assert len(kicad) == 8


def test_not_found_explains_and_suggests(libs):
    with pytest.raises(ValueError, match=r"'Parts:LM' not found\. Similar: Parts:LM1, "):
        libinfo.symbol_info("Parts:LM")
    with pytest.raises(ValueError, match="No symbol library named 'Prts'.*Similar: Parts:LM1"):
        libinfo.symbol_info("Prts:LM1")
    with pytest.raises(ValueError, match="expected 'Library:Name'"):
        libinfo.footprint_info("R_0603")


# ── Footprint details ───────────────────────────────────────────────────────

ODD_FOOTPRINT = """(footprint "Odd" (version 20240108) (generator "test") (layer "F.Cu")
 (descr "An odd one") (tags "odd test") (attr through_hole exclude_from_bom)
 (fp_arc (start -3 0) (mid 0 -3) (end 3 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
 (fp_line (start 3 0) (end -3 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
 (fp_circle (center 1 1) (end 1 3) (stroke (width 0.1) (type solid)) (fill none) (layer "F.Fab"))
 (fp_text user "far away" (at 50 50) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.1))))
 (fp_poly (pts (xy 0 0) (xy 2 0) (xy 2 1.5)) (stroke (width 0.05) (type solid)) (fill none)
  (layer "B.CrtYd"))
 (pad "1" thru_hole oval (at -1 2 45) (size 2 3) (drill oval 0.8 1.6 (offset 0.1 0.2))
  (layers "*.Cu" "*.Mask"))
 (pad "2" thru_hole circle (at 1 0) (size 2 2) (drill 1) (layers "*.Cu" "*.Mask"))
 (pad "2" smd roundrect (at 2 0) (size 1 2) (layers "F.Cu" "F.Mask") (roundrect_rratio 0.25))
 (model "${KIPRJMOD}/odd.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))
)
"""


@pytest.fixture
def odd(tmp_path):
    (tmp_path / "Odd.pretty").mkdir()
    (tmp_path / "Odd.pretty" / "Odd.kicad_mod").write_text(ODD_FOOTPRINT)
    (tmp_path / "fp-lib-table").write_text(
        table("footprint", row("Odd", "${KIPRJMOD}/Odd.pretty")))
    return tmp_path


def test_footprint_info(odd):
    info = libinfo.footprint_info("Odd:Odd", odd)
    assert (info["description"], info["tags"]) == ("An odd one", "odd test")
    assert info["attributes"] == ["through_hole", "exclude_from_bom"]
    assert info["pad_count"] == 2
    assert info["pads"][0] == {
        "number": "1", "type": "thru_hole", "shape": "oval", "x": -1, "y": 2, "rotation": 45,
        "width": 2, "height": 3, "layers": ["*.Cu", "*.Mask"],
        "drill": {"shape": "oval", "width": 0.8, "height": 1.6},
        "shape_offset": {"x": 0.1, "y": 0.2},
    }
    assert info["pads"][1]["drill"] == {"shape": "circle", "width": 1, "height": 1}
    assert "drill" not in info["pads"][2] and info["pads"][2]["corner_ratio"] == 0.25
    assert info["courtyard"] == {
        "x_min": -3, "y_min": -3, "x_max": 3, "y_max": 0, "width": 6, "height": 3}
    model = {"path": "${KIPRJMOD}/odd.step", "resolved_path": f"{odd}/odd.step"}
    assert info["models"] == [{**model, "exists": False}]
    (odd / "odd.step").write_text("")
    assert libinfo.footprint_info("Odd:Odd", odd)["models"] == [{**model, "exists": True}]


def test_curve_extent_follows_the_curve():
    """Not its control points at x = -4, which pcbnew's bounding box includes."""
    from kicad_mcp.sexp_parser import parse

    curve = parse("(fp_curve (pts (xy -2 0) (xy -4 0) (xy -4 1) (xy -2 1)) (layer F.Fab))")
    xs, ys = zip(*geometry.extent_points(curve))
    assert (min(xs), max(xs), min(ys), max(ys)) == pytest.approx((-3.5, -2, 0, 1))


@pytest.mark.parametrize("start, end", [("3 0", "-3 0"), ("-3 0", "3 0")])
@pytest.mark.parametrize("mid_y", [3, -3])
def test_arc_extent_in_both_directions(start, end, mid_y):
    from kicad_mcp.sexp_parser import parse

    arc = parse(f"(fp_arc (start {start}) (mid 0 {mid_y}) (end {end}) (layer F.CrtYd))")
    xs, ys = zip(*geometry.extent_points(arc))
    expected = (-3, 3, min(0, mid_y), max(0, mid_y))
    assert (min(xs), max(xs), min(ys), max(ys)) == pytest.approx(expected)


def test_kicad_5_arcs():
    """Up to KiCad 5 an arc was centre, first point and sweep angle."""
    from kicad_mcp.sexp_parser import parse

    arc = parse("(fp_arc (start 0 0) (end 2 0) (angle 180) (layer F.CrtYd) (width 0.05))")
    xs, ys = zip(*geometry.extent_points(arc))
    assert (min(xs), max(xs), min(ys), max(ys)) == pytest.approx((-2, 2, 0, 2))


def _compare_with_pcbnew(pcbnew, directory: Path, name: str, info: dict) -> None:
    mm = pcbnew.ToMM
    footprint = pcbnew.FootprintLoad(str(directory), name)
    kicad_pads = sorted(
        (p.GetNumber(), mm(p.GetPosition().x), mm(p.GetPosition().y), mm(p.GetSizeX()),
         mm(p.GetSizeY()), mm(p.GetDrillSizeX()), mm(p.GetDrillSizeY()))
        for p in footprint.Pads()
    )
    none = {"width": 0, "height": 0}
    our_pads = sorted(
        (p["number"], p["x"], p["y"], p["width"], p["height"],
         p.get("drill", none)["width"], p.get("drill", none)["height"])
        for p in info["pads"]
    )
    assert [p[0] for p in our_pads] == [p[0] for p in kicad_pads]
    for ours, kicad in zip(our_pads, kicad_pads):
        assert ours[1:] == pytest.approx(kicad[1:], abs=1e-4)

    for layer, key in ((pcbnew.F_CrtYd, "courtyard"), (pcbnew.B_CrtYd, "courtyard_back"),
                       (pcbnew.F_Fab, "body")):
        boxes = []
        for item in footprint.GraphicalItems():
            if item.GetLayer() == layer and isinstance(item, pcbnew.PCB_SHAPE):
                item.SetWidth(0)
                boxes.append(item.GetBoundingBox())
        ours = info[key]
        assert (ours is None) == (not boxes), key
        if boxes:
            kicad = (min(b.GetLeft() for b in boxes), min(b.GetTop() for b in boxes),
                     max(b.GetRight() for b in boxes), max(b.GetBottom() for b in boxes))
            assert (ours["x_min"], ours["y_min"], ours["x_max"], ours["y_max"]) == pytest.approx(
                [mm(v) for v in kicad], abs=2e-3), key


def test_footprint_geometry_matches_pcbnew(odd):
    pcbnew = pytest.importorskip("pcbnew")
    _compare_with_pcbnew(
        pcbnew, odd / "Odd.pretty", "Odd", libinfo.footprint_info("Odd:Odd", odd))


@needs_footprint_libs
@pytest.mark.parametrize("lib_id", [
    "Resistor_SMD:R_0603_1608Metric",
    "Package_TO_SOT_THT:TO-220-3_Vertical",
    "Connector_USB:USB_C_Receptacle_GCT_USB4085",
])
def test_stock_footprints_match_pcbnew(lib_id):
    # Few on purpose: pcbnew keeps about 18 MB per footprint it loads
    pcbnew = pytest.importorskip("pcbnew")
    lib_name, name = lib_id.split(":")
    _compare_with_pcbnew(
        pcbnew, library.footprint_dir() / f"{lib_name}.pretty", name,
        libinfo.footprint_info(lib_id))
