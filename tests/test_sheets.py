"""Adding sheets, labels, texts and other items; KiCad has to accept them."""

import shutil
from pathlib import Path

import pytest

from kicad_mcp import cli, library, schematic, sheet_items, sheets
from kicad_mcp.schematic import read_schematic
from kicad_mcp.sexp_parser import parse, parse_file
from tests.conftest import needs_kicad_cli, needs_symbol_libs
from tests.schematic_helpers import BAR_PART, add_test_parts, make_design, nets, place

# KiCad 9 moved it
NPN = ("Device:Q_NPN_BCE" if library.load_symbol("Device", "Q_NPN_BCE")
       else "Transistor_BJT:Q_NPN_BCE")

pytestmark = needs_kicad_cli


@pytest.fixture
def sch(tmp_path):
    path = str(tmp_path / "main.kicad_sch")
    add_test_parts(path)
    (tmp_path / "main.kicad_pro").write_text("{}")
    return path


def references(path):
    return sorted(c.ref for c in cli.load_netlist(path).components)


def erc_types(path):
    return {v.type for v in cli.run_erc(path)} - {
        "lib_symbol_issues", "pin_not_connected", "label_dangling", "endpoint_off_grid"}


class TestAddSheet:
    PINS = [{"name": "VIN"}, {"name": "EN", "shape": "passive"},
            {"name": "VOUT", "shape": "output", "side": "right"},
            {"name": "UP", "side": "top", "offset": 5.08}, {"name": "DOWN", "side": "bottom"}]

    def test_new_file_connects_through_every_side(self, sch, tmp_path):
        (tmp_path / "sub").mkdir()
        result = sheets.add_sheet(sch, "Power", "sub/power.kicad_sch", 50.8, 50.8, pins=self.PINS)
        child = result["file"]
        assert result["created_file"] and child == str(tmp_path / "sub/power.kicad_sch")
        assert "pins_without_label" not in result
        labels = {lbl.name: lbl for lbl in read_schematic(child).labels}
        add_test_parts(child)
        for i, pin in enumerate(result["pins"]):
            place(sch, f"P{i + 1}", pin["x"], pin["y"])
            at = labels[pin["name"]].position
            place(child, f"P{i + 11}", at.x, at.y)
        assert nets(sch) == sorted(
            [{f"P{i + 1}.1", f"P{i + 11}.1"} for i in range(5)], key=sorted)
        assert erc_types(sch) == set()

    def test_reusing_a_file_numbers_its_parts(self, sch):
        child = sheets.add_sheet(sch, "One", "amp.kicad_sch", 50.8, 50.8,
                                 pins=[{"name": "IN"}])["file"]
        add_test_parts(child)
        place(child, "P1", 25.4, 25.4)
        place(sch, "P2", 25.4, 25.4)
        result = sheets.add_sheet(sch, "Two", "amp.kicad_sch", 50.8, 76.2)
        assert result["created_file"] is False
        assert [p["name"] for p in result["pins"]] == ["IN"]
        assert result["references"] == {"P": ["P3"]}
        assert references(sch) == ["P1", "P2", "P3"]
        assert [s.pages for s in read_schematic(sch).sheets] == [["2"], ["3"]]

    def test_adopting_a_standalone_design(self, sch, tmp_path):
        """A schematic with a sheet of its own keeps its free references."""
        folder = tmp_path / "other"
        folder.mkdir()
        other, _ = make_design(folder)
        place(other, "P1", 25.4, 25.4)
        place(folder / "sub.kicad_sch", "P2", 25.4, 25.4)
        place(sch, "P1", 25.4, 25.4)
        (folder / "design.kicad_pro").unlink()
        sheets.add_sheet(sch, "Other", "other/design.kicad_sch", 50.8, 50.8)
        assert references(sch) == ["P1", "P2", "P3", "P4"]
        pages = [p for path in (sch, other) for s in read_schematic(path).sheets for p in s.pages]
        assert len(pages) == 5  # three uses here, two in the design as it was

    def test_refuses_loops_and_bad_input(self, sch, tmp_path):
        child = sheets.add_sheet(sch, "One", "one.kicad_sch", 50.8, 50.8)["file"]
        before = Path(sch).read_text(), Path(child).read_text()
        for path, name, file, pins, message in (
            (child, "Back", "main.kicad_sch", None, "can't contain itself"),
            (sch, "Self", "main.kicad_sch", None, "can't contain itself"),
            (sch, "One", "two.kicad_sch", None, "already has a sheet"),
            (sch, "Two", "two.kicad_pcb", None, "Not a schematic"),
            (sch, "Two", "two.kicad_sch", [{"name": "A", "offset": 500}], "along a side"),
            (sch, "Two", "two.kicad_sch", [{"name": "A"}, {"name": "A"}], "already has a pin"),
            (sch, "Two", "two.kicad_sch", [{"name": "A", "side": "up"}], "side must be"),
        ):
            with pytest.raises(ValueError, match=message):
                sheets.add_sheet(path, name, file, 101.6, 50.8, height=12.7, pins=pins)
        assert (Path(sch).read_text(), Path(child).read_text()) == before
        assert not (tmp_path / "two.kicad_sch").exists()

    def test_pins_for_new_labels(self, sch):
        child = sheets.add_sheet(sch, "One", "one.kicad_sch", 50.8, 50.8,
                                 pins=[{"name": "A"}])["file"]
        sheet_items.add_hierarchical_label(child, "B", 25.4, 25.4, 0, "output")
        result = sheets.add_sheet_pins(sch, "One")
        assert [(p["name"], p["x"]) for p in result["pins"]] == [("B", 76.2)]
        assert sheets.add_sheet_pins(sch, "One", [{"name": "C"}])["pins_without_label"] == ["C"]
        assert "hier_label_mismatch" in erc_types(sch)
        with pytest.raises(ValueError, match="No sheet"):
            sheets.add_sheet_pins(sch, "Nope")


class TestLabels:
    def test_turned_label_still_connects(self, tmp_path):
        root, sub = make_design(tmp_path)
        place(sub, "P1", 50.8, 50.8)
        place(root, "P5", 101.6, 55.88)
        (label,) = read_schematic(sub).labels
        assert sheet_items.move_label(sub, label.uuid, rotation=90) == {"moved": True}
        assert nets(root) == [{"P1.1", "P5.1"}]
        node = parse_file(sub).find("hierarchical_label")
        assert node.find("effects").find("justify").children[1:] == ["left"]
        assert sheet_items.move_label(sub, label.uuid, 76.2, 76.2) == {"moved": True}
        assert nets(root) == []

    def test_reports_the_wire_it_left(self, sch):
        place(sch, "P1", 25.4, 25.4)
        schematic.add_wire(sch, [(25.4, 25.4), (50.8, 25.4)])
        uuid = schematic.add_global_label(sch, "X", 50.8, 25.4)
        result = sheet_items.move_label(sch, uuid, 76.2, 25.4)
        assert result == {"moved": True, "open_ends": [{"x": 50.8, "y": 25.4}]}
        prop = parse_file(sch).find("global_label").find("property")
        assert prop.find("at").children[1:3] == [76.2, 25.4]
        assert sheet_items.move_label(sch, "nope", 0, 0) == {"moved": False}


class TestTextAndTitle:
    def test_kicad_plots_them(self, sch, tmp_path):
        sheet_items.add_text(sch, 'Two "lines"\nof text', 50.8, 50.8, 90, 2.54)
        fields = sheet_items.set_title_block(sch, title="My board", rev="B", comments={"2": "note"})
        assert fields == {"title": "My board", "rev": "B", "comment2": "note"}
        cli._run_kicad_cli(["sch", "export", "svg", "--output", str(tmp_path)], sch, "Plot")
        svg = next(tmp_path.glob("*.svg")).read_text()
        for text in ("lines", "of text", "My board", "note"):
            assert text in svg
        (text,) = read_schematic(sch).texts
        assert (text.text, text.rotation) == ('Two "lines"\nof text', 90)

    def test_change_keeps_and_empty_removes(self, sch):
        sheet_items.set_title_block(sch, title="T", date="today", comments={1: "a", 9: "b"})
        assert sheet_items.set_title_block(sch, date="", comments={1: ""}, company="C") == {
            "title": "T", "company": "C", "comment9": "b"}
        assert sheet_items.set_title_block(sch, title="", company="", comments={9: ""}) == {}
        assert parse_file(sch).find("title_block") is None
        with pytest.raises(ValueError, match="1 to 9"):
            sheet_items.set_title_block(sch, comments={10: "x"})


class TestFlags:
    def test_kicad_sees_them_on_every_unit(self, tmp_path):
        root, sub = make_design(tmp_path)
        place(root, "B1", 25.4, 25.4, BAR_PART)
        assert schematic.set_part_flags(root, "B1", dnp=True, in_bom=False) == {
            "updated": True, "units": [1]}
        (part,) = cli.load_netlist(root).components
        assert (part.dnp, part.in_bom) == (True, False)
        schematic.set_part_flags(root, "B1", dnp=False)
        (part,) = cli.load_netlist(root).components
        assert (part.dnp, part.in_bom) == (False, False)

    def test_reused_sheet_shares_them(self, tmp_path):
        root, sub = make_design(tmp_path)
        place(sub, "P1", 25.4, 25.4)
        assert schematic.set_part_flags(sub, "P2", on_board=False)["also_affects"] == ["P1"]
        assert schematic.set_part_flags(sub, "P9", dnp=True)["updated"] is False
        with pytest.raises(ValueError, match="at least one"):
            schematic.set_part_flags(sub, "P1")

    @needs_symbol_libs
    def test_units_on_other_sheets(self, tmp_path):
        root, sub = make_design(tmp_path)
        place(root, "U1", 25.4, 25.4, "Amplifier_Operational:LM358", unit=1)
        place(sub, "U1", 25.4, 25.4, "Amplifier_Operational:LM358", unit=2)
        result = schematic.set_part_flags(root, "U1", dnp=True)
        assert result["units"] == [1, 2] and result["files"] == sorted((root, sub))


class TestMirrorAndMoveWire:
    @needs_symbol_libs
    @pytest.mark.parametrize("mirror", ["x", "y"])
    @pytest.mark.parametrize("rotation", [0, 90])
    def test_pins_are_where_kicad_has_them(self, sch, mirror, rotation):
        place(sch, "Q1", 50.8, 50.8, NPN, rotation=rotation, mirror=mirror)
        pins = schematic.get_pin_positions(sch, "Q1")
        for i, pin in enumerate(pins):
            place(sch, f"P{i + 1}", pin["x"], pin["y"])
        assert nets(sch) == sorted(
            [{f"P{i + 1}.1", f"Q1.{p['pin_number']}"} for i, p in enumerate(pins)], key=sorted)

    @needs_symbol_libs
    def test_mirroring_equals_placing_mirrored(self, sch):
        place(sch, "R1", 50.8, 50.8, "Device:R", rotation=90)
        schematic.relocate_symbol(sch, "R1", 76.2, 50.8, 0, mirror="y")
        place(sch, "R2", 76.2, 50.8, "Device:R", mirror="y")
        moved, placed = parse_file(sch).find_all("symbol")
        for node in (moved, placed):
            for tag in ("uuid", "instances"):
                node.remove_child(node.find(tag))
        fields = [[p.find("at") for p in s.find_all("property")] for s in (moved, placed)]
        assert fields[0] == fields[1]
        assert moved.find("mirror") == placed.find("mirror") == parse("(mirror y)")
        schematic.relocate_symbol(sch, "R1", 76.2, 50.8, mirror="none")
        assert read_schematic(sch).symbols[0].mirror is None
        with pytest.raises(ValueError, match="mirror must be"):
            schematic.relocate_symbol(sch, "R1", 0, 0, mirror="z")

    def test_moving_a_wire(self, sch):
        for name, x, y in (("P1", 25.4, 25.4), ("P2", 50.8, 25.4), ("P3", 38.1, 50.8),
                           ("P4", 25.4, 63.5), ("P5", 50.8, 63.5)):
            place(sch, name, x, y)
        schematic.add_wires(sch, [[(25.4, 25.4), (50.8, 25.4)], [(25.4, 63.5), (50.8, 63.5)]])
        branch = schematic.add_wire(sch, [(38.1, 50.8), (38.1, 25.4)])
        result = sheet_items.move_wire(sch, branch, [(38.1, 50.8), (38.1, 63.5)])
        assert result["junctions_removed"] == [{"x": 38.1, "y": 25.4}]
        assert result["junctions_added"] == [{"x": 38.1, "y": 63.5}]
        assert "open_ends" not in result
        assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1", "P5.1"}]
        assert sheet_items.move_wire(sch, "nope", [(0, 0), (2.54, 0)]) == {"moved": False}


def test_batches_place_nothing_on_an_error(sch):
    before = Path(sch).read_text()
    with pytest.raises(ValueError, match="already placed"):
        schematic.place_symbols(sch, [
            {"lib_id": "T:P", "reference": "P1", "x": 0, "y": 0},
            {"lib_id": "T:P", "reference": "P1", "x": 25.4, "y": 0}])
    assert Path(sch).read_text() == before


@pytest.mark.skipif(not Path("/usr/share/kicad/demos/video").is_dir(), reason="no KiCad demos")
def test_unrelated_content_is_untouched(tmp_path):
    path = tmp_path / "video.kicad_sch"
    shutil.copyfile("/usr/share/kicad/demos/video/video.kicad_sch", path)
    before = path.read_text().splitlines()
    sheet_items.add_text(str(path), "note", 25.4, 25.4)
    after = path.read_text().splitlines()
    start = next(i for i, (a, b) in enumerate(zip(before, after)) if a != b)
    added = len(after) - len(before)
    assert after[:start] + after[start + added:] == before
