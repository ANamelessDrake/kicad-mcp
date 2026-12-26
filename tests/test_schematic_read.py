"""Reading every kind of schematic item, and turning symbols like KiCad does."""

import glob
from collections import Counter
from pathlib import Path

import pytest

from kicad_mcp import library, schematic
from kicad_mcp.schematic import read_schematic
from kicad_mcp.sexp_parser import parse, parse_file, write_file
from tests.conftest import needs_kicad_cli, needs_symbol_libs
from tests.schematic_helpers import BAR_PART, add_test_parts, make_design, nets, place

DEMOS = "/usr/share/kicad/demos"
needs_demos = pytest.mark.skipif(not Path(DEMOS).is_dir(), reason="KiCad demos not installed")


@needs_demos
def test_reads_every_item_of_a_kicad_file():
    path = f"{DEMOS}/video/video.kicad_sch"
    root, data = parse_file(path), read_schematic(path)
    counts = Counter(c.tag for c in root.children if hasattr(c, "tag"))
    assert len(data.wires) == counts["wire"]
    assert len(data.buses) == counts["bus"] > 0
    assert len(data.bus_entries) == counts["bus_entry"]
    assert len(data.junctions) == counts["junction"] > 0
    assert len(data.no_connects) == counts["no_connect"]
    assert len(data.sheets) == counts["sheet"] > 0
    assert len(data.texts) == counts["text"] + counts["text_box"]
    assert len(data.labels) == sum(
        counts[t] for t in ("label", "global_label", "hierarchical_label"))
    assert data.title_block["title"] and data.paper
    muxdata = next(s for s in data.sheets if s.file == "muxdata.kicad_sch")
    assert any(p.name == "X_DIN" and p.shape == "input"
               and (p.position.x, p.position.y) == (285.75, 109.22) for p in muxdata.pins)


def test_flags_title_and_hierarchical_labels(tmp_path):
    root, sub = make_design(tmp_path)
    place(sub, "P1", 25.4, 25.4)
    tree = parse_file(sub)
    sym = tree.find("symbol")
    for tag, value in (("dnp", "yes"), ("in_bom", "no"), ("on_board", "no")):
        sym.find(tag).children[1] = value
    tree.children.insert(5, parse('(title_block (title "T") (rev "2") (comment 3 "note"))'))
    write_file(sub, tree)

    data = read_schematic(sub)
    (part,) = data.symbols
    assert (part.dnp, part.in_bom, part.on_board) == (True, False, False)
    assert data.title_block == {"title": "T", "rev": "2", "comment3": "note"}
    (label,) = data.labels
    assert (label.label_type, label.name, label.shape) == ("hierarchical_label", "IN", "input")
    assert [(s.name, s.file, s.pages) for s in read_schematic(root).sheets] == [
        ("left", "sub.kicad_sch", ["2"]), ("right", "sub.kicad_sch", ["3"])]


def _fields(sym):
    return {str(p.children[1]): tuple(schematic._read_at(p)) for p in sym.find_all("property")}


@needs_demos
def test_turned_fields_land_where_kicad_puts_them():
    """Undo KiCad's own rotation of a symbol's fields, then redo it.

    Fields that nobody dragged by hand sit at the library position turned with
    the symbol, so turning the unrotated position must give KiCad's.
    """
    checked = Counter()
    for path in glob.glob(f"{DEMOS}/*/*.kicad_sch"):
        root = parse_file(path)
        for sym in root.find_all("symbol"):
            lib_sym = schematic._find_lib_symbol(root, schematic._symbol_lib_key(sym))
            x, y, rotation = schematic._read_at(sym)
            mirror = schematic._symbol_mirror(sym)
            if lib_sym is None or (rotation == 0 and mirror is None):
                continue
            for name in ("Reference", "Value"):
                lib_x, lib_y, _ = schematic._read_at(schematic._lib_property(lib_sym, name))
                field_x, field_y, _ = schematic._read_at(schematic._lib_property(sym, name))
                actual = (field_x - x, field_y - y)
                turned = schematic._turn_offset(lib_x, -lib_y, (0, None), (rotation, mirror))
                if turned == pytest.approx((lib_x, -lib_y), abs=0.01):
                    continue  # the same either way, proves nothing
                if actual == pytest.approx(turned, abs=0.01):
                    checked["turned"] += 1
                    back = schematic._turn_offset(*actual, (rotation, mirror), (0, None))
                    assert back == pytest.approx((lib_x, -lib_y), abs=0.01)
                elif actual == pytest.approx((lib_x, -lib_y), abs=0.01):
                    checked["not turned"] += 1
    assert checked["turned"] > max(100, 20 * checked["not turned"])


@needs_symbol_libs
@pytest.mark.parametrize("start", [0, 90, 180, 270])
@pytest.mark.parametrize("end", [0, 90, 180, 270])
def test_rotating_equals_placing_rotated(tmp_path, start, end):
    path = str(tmp_path / "r.kicad_sch")
    place(path, "R1", 50.8, 50.8, "Device:R", rotation=start)
    schematic.move_symbol(path, "R1", 76.2, 63.5, end)
    place(path, "R2", 76.2, 63.5, "Device:R", rotation=end)
    moved, placed = parse_file(path).find_all("symbol")
    assert _fields(moved) == _fields(placed)


class TestRenamedLibrarySymbols:
    """KiCad stores a second version of a library symbol under a (lib_name ...)."""

    @pytest.fixture
    def path(self, tmp_path):
        path = str(tmp_path / "l.kicad_sch")
        add_test_parts(path)
        place(path, "B1", 50.8, 50.8, BAR_PART)
        root = parse_file(path)
        variant = parse(
            '(symbol "BAR_1" (symbol "BAR_1_1_1" (pin passive line (at 0 10.16 270) (length 2.54) '
            '(name "~" (effects (font (size 1.27 1.27)))) '
            '(number "1" (effects (font (size 1.27 1.27)))))))')
        root.find("lib_symbols").append(variant)
        sym = root.find("symbol")
        sym.children.insert(1, parse('(lib_name "BAR_1")'))
        write_file(path, root)
        return path

    def test_pins_come_from_the_variant(self, path):
        assert schematic.get_pin_positions(path, "B1") == [
            {"pin_number": "1", "pin_name": "", "unit": 1, "x": 50.8, "y": 40.64}]

    @needs_kicad_cli
    def test_kicad_agrees(self, path):
        place(path, "P1", 50.8, 40.64)
        assert nets(path) == [{"B1.1", "P1.1"}]

    def test_cleanup_keeps_it(self, path):
        assert "BAR_1" not in schematic.cleanup_lib_symbols(path)
        assert schematic.delete_lib_symbol(path, "BAR_1")["deleted"] is False


def test_missing_symbol_names_the_searched_library(tmp_path):
    (tmp_path / "mine.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20231120) (generator "x"))\n')
    (tmp_path / "sym-lib-table").write_text(
        '(sym_lib_table (version 7) (lib (name "mine") (type "KiCad") '
        '(uri "${KIPRJMOD}/mine.kicad_sym") (options "") (descr "")))\n')
    with pytest.raises(ValueError) as error:
        place(str(tmp_path / "x.kicad_sch"), "U1", 0, 0, "mine:NOPE")
    assert str(tmp_path / "mine.kicad_sym") in str(error.value)
    assert str(library.symbol_dir()) not in str(error.value)
