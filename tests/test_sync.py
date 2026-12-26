"""Tests for updating a board from its schematic, checked by KiCad's own comparison."""

import json
import shutil
from pathlib import Path

import pytest

from kicad_mcp import cli, layout, pcb, schematic, sync
from kicad_mcp.board_items import item_uuid
from kicad_mcp.sexp_parser import QuotedString, parse, parse_file, write_file
from tests.conftest import KICAD_MAJOR, needs_footprint_libs, needs_kicad_cli, needs_symbol_libs

pytestmark = [needs_symbol_libs, needs_footprint_libs, needs_kicad_cli]

R0603 = "Resistor_SMD:R_0603_1608Metric"
R0805 = "Resistor_SMD:R_0805_2012Metric"
R1206 = "Resistor_SMD:R_1206_3216Metric"


def _place(sch, ref, value, x, nets, footprint=R0603, lib_id="Device:R"):
    """Place a two-pin part with a label (or power symbol, "power:X") on each pin."""
    schematic.place_symbol(sch, lib_id, ref, value, footprint, x, 50.8)
    pins = {p["pin_number"]: p for p in schematic.get_pin_positions(sch, ref)}
    for number, net in zip("12", nets):
        if net.startswith("power:"):
            schematic.add_power_symbol(sch, net[6:], pins[number]["x"], pins[number]["y"])
        elif net:
            schematic.add_label(sch, net, pins[number]["x"], pins[number]["y"])


@pytest.fixture
def design(tmp_path):
    """R1 between A and GND, R2 between A and B, synced to a board."""
    sch, board = str(tmp_path / "d.kicad_sch"), str(tmp_path / "d.kicad_pcb")
    _place(sch, "R1", "1k", 50.8, ("A", "power:GND"))
    _place(sch, "R2", "2k", 76.2, ("A", "B"))
    pcb.sync_from_schematic(sch, board)
    return sch, board


def _edit_symbol(sch, ref, **properties):
    for name, value in properties.items():
        schematic.set_symbol_property(sch, ref, name, value)


def _set_symbol_flag(sch, ref, flag, value):
    root = parse_file(sch)
    for sym in root.find_all("symbol"):
        if any(p.children[1:3] == ["Reference", ref] for p in sym.find_all("property")):
            sym.find(flag).children[1] = value
    write_file(sch, root)


def _delete_symbol(sch, ref):
    uuid = next(s.uuid for s in schematic.read_schematic(sch).symbols if s.reference == ref)
    assert schematic.delete_by_uuid(sch, uuid)


def _parity(board):
    violations, note = cli.run_drc_with_parity(board)
    assert note is None
    return [v.message for v in violations if v.category == "parity"]


def _footprint(board, ref):
    return pcb._find_footprint(parse_file(board), ref)


def _pad_nets(board, ref):
    return {str(p.children[1]): sync._pad_net(p) for p in _footprint(board, ref).find_all("pad")}


class TestUpdate:
    def test_changed_value_footprint_and_reference(self, design):
        """Used to keep R1 as it was, leave the old R2 and add R5 as a new part."""
        sch, board = design
        pcb.move_footprint(board, "R1", 30, 40, 90)
        pcb.flip_footprint(board, "R1", "B.Cu")
        pcb.move_footprint(board, "R2", 60, 40, 45)
        before = {r: _footprint(board, r) for r in ("R1", "R2")}
        _edit_symbol(sch, "R1", Value="47k", Footprint=R0805)
        _edit_symbol(sch, "R2", Reference="R5")

        result = pcb.sync_from_schematic(sch, board)

        assert result["added_footprints"] == [] and result["not_in_schematic"] == []
        changes = {c["ref"]: c for c in result["updated_footprints"]}
        assert changes["R1"] == {"ref": "R1", "footprint": [R0603, R0805], "value": ["1k", "47k"]}
        assert changes["R5"]["reference"] == ["R2", "R5"]
        assert {f.reference: (f.value, f.footprint_lib) for f in pcb.read_pcb(board).footprints} == {
            "R1": ("47k", R0805), "R5": ("2k", R0603)}
        for old, new in (("R1", "R1"), ("R2", "R5")):
            now = _footprint(board, new)
            for tag in ("at", "layer", "uuid", "path"):
                assert now.find(tag).children == before[old].find(tag).children
        assert _pad_nets(board, "R1") == {"1": "/A", "2": "GND"}
        assert _parity(board) == []

    def test_replaced_footprint_has_kicads_geometry(self, design):
        """KiCad compares each footprint with its library, side and rotation included."""
        sch, board = design
        pcb.move_footprint(board, "R1", 30, 40, 30)
        pcb.flip_footprint(board, "R1", "B.Cu")
        _edit_symbol(sch, "R1", Footprint=R1206)
        pcb.sync_from_schematic(sch, board)
        assert [v.message for v in cli.run_drc(board) if v.type == "lib_footprint_mismatch"] == []

    def test_locked_footprint_stays_locked_when_replaced(self, design):
        sch, board = design
        root = parse_file(board)
        pcb._find_footprint(root, "R1").children.insert(2, parse("(locked yes)"))
        write_file(board, root)
        _edit_symbol(sch, "R1", Footprint=R0805)
        pcb.sync_from_schematic(sch, board)
        assert _footprint(board, "R1").find_value("locked") == "yes"
        assert _parity(board) == []

    def test_swapped_references_follow_the_symbols(self, design):
        sch, board = design
        r1, r2 = (item_uuid(_footprint(board, r)) for r in ("R1", "R2"))
        _edit_symbol(sch, "R1", Reference="R9")
        _edit_symbol(sch, "R2", Reference="R1")
        _edit_symbol(sch, "R9", Reference="R2")
        result = pcb.sync_from_schematic(sch, board)
        assert result["added_footprints"] == []
        assert item_uuid(_footprint(board, "R2")) == r1
        assert item_uuid(_footprint(board, "R1")) == r2
        assert _parity(board) == []

    def test_unlinked_footprint_is_matched_by_reference_and_linked(self, design):
        sch, board = design
        root = parse_file(board)
        for fp in root.find_all("footprint"):
            for tag in ("path", "sheetname", "sheetfile"):
                if fp.find(tag):
                    fp.remove_child(fp.find(tag))
        write_file(board, root)
        result = pcb.sync_from_schematic(sch, board)
        assert result["added_footprints"] == []
        symbols = {s.reference: s.uuid for s in schematic.read_schematic(sch).symbols}
        for ref in ("R1", "R2"):
            assert _footprint(board, ref).find_value("path") == f"/{symbols[ref]}"
            assert _footprint(board, ref).find_value("sheetfile") == "d.kicad_sch"

    def test_attributes_and_fields(self, design):
        sch, board = design
        _set_symbol_flag(sch, "R1", "dnp", "yes")
        _set_symbol_flag(sch, "R2", "in_bom", "no")
        _edit_symbol(sch, "R2", LCSC="C25804")
        result = pcb.sync_from_schematic(sch, board)
        changes = {c["ref"]: c for c in result["updated_footprints"]}
        assert changes["R1"]["dnp"] == [False, True]
        assert changes["R2"]["exclude_from_bom"] == [False, True]
        assert changes["R2"]["fields"]["LCSC"] == ["", "C25804"]
        assert _parity(board) == []
        _set_symbol_flag(sch, "R1", "dnp", "no")
        pcb.sync_from_schematic(sch, board)
        assert "dnp" not in sync._attributes(_footprint(board, "R1"))
        assert _parity(board) == []

    def test_pin_that_lost_its_net_is_cleared(self, design):
        """Pads that no symbol pin stands for must not keep an old net."""
        sch, board = design
        pcb.assign_net_to_pad(board, "R1", "2", "OLD")
        root = parse_file(board)
        pad = pcb._find_footprint(root, "R1").find_all("pad")[1]
        pad.children[1] = type(pad.children[1])("99")
        write_file(board, root)
        result = pcb.sync_from_schematic(sch, board)
        assert result["cleared_pads"] == 1
        assert _pad_nets(board, "R1") == {"1": "/A", "99": ""}
        assert "OLD" in result["removed_nets"]
        assert "no pad for symbol pin(s) 2" in result["warnings"][0]

    def test_unavailable_replacement_keeps_the_part_and_says_why(self, design, tmp_path):
        sch, board = design
        (tmp_path / "fp-lib-table").write_text(
            '(fp_lib_table (version 7) (lib (name "Resistor_SMD") (type "KiCad") '
            '(uri "${KICAD8_FOOTPRINT_DIR}/Resistor_SMD.pretty") (options "") (descr "") (disabled)))')
        _edit_symbol(sch, "R1", Footprint=R0805)
        _place(sch, "R3", "3k", 101.6, ("A", "B"))
        result = pcb.sync_from_schematic(sch, board)
        reasons = {s["ref"]: s["reason"] for s in result["skipped_footprints"]}
        assert reasons["R1"].startswith(f"kept {R0603}: ")
        assert all("disabled in the library table" in r for r in reasons.values())
        assert set(reasons) == {"R1", "R3"}
        assert _footprint(board, "R1").children[1] == R0603

    def test_second_sync_changes_nothing(self, design):
        sch, board = design
        before, stamp = Path(board).read_bytes(), Path(board).stat().st_mtime_ns
        result = pcb.sync_from_schematic(sch, board)
        assert result["changed"] is False and result["updated_footprints"] == []
        assert (Path(board).read_bytes(), Path(board).stat().st_mtime_ns) == (before, stamp)

    def test_root_sheet_name_is_the_one_of_kicads_own_update(self, design):
        """Its window writes a name that the netlists of kicad-cli don't have."""
        sch, board = design
        assert _footprint(board, "R1").find_value("sheetname") == ("Root" if KICAD_MAJOR < 9 else "/")
        root = parse_file(board)
        for fp in root.find_all("footprint"):
            fp.find("sheetname").children[1] = QuotedString("Wurzel")  # translated
        write_file(board, root)
        assert pcb.sync_from_schematic(sch, board)["changed"] is False

    def test_dry_run_reports_without_writing(self, design, tmp_path):
        sch, board = design
        before = Path(board).read_bytes()
        _edit_symbol(sch, "R1", Value="47k", Footprint=R0805)
        plan = pcb.sync_from_schematic(sch, board, dry_run=True)
        assert Path(board).read_bytes() == before
        done = pcb.sync_from_schematic(sch, board)
        assert plan.pop("dry_run") and not done.pop("dry_run")
        assert plan == done and plan["changed"]
        new = tmp_path / "new.kicad_pcb"
        assert pcb.sync_from_schematic(sch, str(new), dry_run=True)["added_footprints"] == ["R1", "R2"]
        assert not new.exists()

    def test_unannotated_symbol_is_reported(self, design):
        sch, board = design
        _place(sch, "R3", "3k", 101.6, ("A", "B"))
        _edit_symbol(sch, "R3", Reference="R?")
        result = pcb.sync_from_schematic(sch, board)
        assert "not annotated" in result["skipped_footprints"][0]["reason"]


    def test_symbol_excluded_from_the_board_is_not_added(self, design):
        sch, board = design
        _place(sch, "R3", "3k", 101.6, ("A", "B"))
        _set_symbol_flag(sch, "R3", "on_board", "no")
        assert pcb.sync_from_schematic(sch, board)["added_footprints"] == []
        assert _parity(board) == []


class TestExtraFootprints:
    def test_reported_then_deleted_on_request(self, design):
        sch, board = design
        _delete_symbol(sch, "R2")
        pcb.place_footprint(board, R0603, "R7", "x", 100, 100)
        pcb.place_footprint(board, R0603, "R8", "x", 100, 110)
        root = parse_file(board)
        pcb._find_footprint(root, "R7").children.insert(2, parse("(locked yes)"))
        sync._set_flag(pcb._find_footprint(root, "R8"), "board_only", True)
        write_file(board, root)

        result = pcb.sync_from_schematic(sch, board)
        assert [f["ref"] for f in result["not_in_schematic"]] == ["R2", "R7"]
        assert result["deleted_footprints"] == []
        assert _footprint(board, "R2") is not None

        result = pcb.sync_from_schematic(sch, board, delete_extra=True)
        assert result["deleted_footprints"] == ["R2"]
        assert [f["ref"] for f in result["not_in_schematic"]] == ["R7"]
        assert {f.reference for f in pcb.read_pcb(board).footprints} == {"R1", "R7", "R8"}
        assert "/B" in result["removed_nets"]


class TestNets:
    def test_copper_follows_a_renamed_net(self, design):
        sch, board = design
        pcb.add_trace(board, "/A", "F.Cu", 0.25, [(0, 0), (10, 0)])
        pcb.add_via(board, "/A", 10, 0)
        pcb.add_zone(board, "/A", "F.Cu", [(0, 0), (10, 0), (10, 10)])
        pcb.add_trace(board, "/B", "F.Cu", 0.25, [(0, 5), (10, 5)])
        schematic.rename_label(sch, "A", "SIG")
        result = pcb.sync_from_schematic(sch, board)
        assert result["renamed_copper"] == [{"from": "/A", "to": "/SIG", "items": 3}]
        data = pcb.read_pcb(board)
        names = {n.number: n.name for n in data.nets}
        assert [names[t.net] for t in data.traces] == ["/SIG", "/B"]
        assert names[data.vias[0].net] == names[data.zones[0].net_number] == "/SIG"
        assert data.zones[0].net_name == "/SIG"
        assert result["removed_nets"] == ["/A"] and result["stale_copper"] == []
        assert _parity(board) == []

    def test_copper_stays_when_pads_went_different_ways(self, design):
        sch, board = design
        pcb.add_trace(board, "/A", "F.Cu", 0.25, [(0, 0), (10, 0)])
        for label, net in zip([l for l in schematic.read_schematic(sch).labels if l.name == "A"], "XY"):
            schematic.delete_by_uuid(sch, label.uuid)
            schematic.add_label(sch, net, label.position.x, label.position.y)
        result = pcb.sync_from_schematic(sch, board)
        assert result["renamed_copper"] == []
        assert result["stale_copper"] == [{"net": "/A", "tracks": 1}]
        assert "/A" in {n.name for n in pcb.read_pcb(board).nets}  # still declared
        assert _parity(board) == []


def _hierarchy(tmp_path):
    """A root sheet that uses one child sheet twice. The child has a part and a loose +5V."""
    root, child = tmp_path / "h.kicad_sch", tmp_path / "child.kicad_sch"
    _place(str(root), "R10", "10k", 50.8, ("TOP", "power:GND"))
    _place(str(child), "R1", "1k", 50.8, ("IN", "power:GND"), R1206)
    schematic.add_power_symbol(str(child), "+5V", 127, 127)
    tree = parse_file(str(root))
    root_uuid = tree.find_value("uuid")
    sheets = {"left": "11111111-1111-4111-8111-111111111111",
              "right": "22222222-2222-4222-8222-222222222222"}
    for i, (name, uuid) in enumerate(sheets.items()):
        tree.children.append(parse(
            f'(sheet (at 100 {50 + 30 * i}) (size 20 20) (uuid "{uuid}")'
            f' (property "Sheetname" "{name}" (at 100 {49 + 30 * i} 0))'
            f' (property "Sheetfile" "child.kicad_sch" (at 100 {71 + 30 * i} 0))'
            f' (instances (project "h" (path "/{root_uuid}" (page "{i + 2}")))))'))
    write_file(str(root), tree)
    tree = parse_file(str(child))
    for n, sym in enumerate(tree.find_all("symbol")):
        prefix = "R" if n == 0 else "#PWR0"
        paths = " ".join(f'(path "/{root_uuid}/{uuid}" (reference "{prefix}{n * 10 + i}") (unit 1))'
                         for i, uuid in enumerate(sheets.values(), 1))
        sym.find("instances").children = parse(f'(instances (project "h" {paths}))').children
    write_file(str(child), tree)
    return str(root), str(tmp_path / "h.kicad_pcb"), sheets


class TestHierarchy:
    def test_reused_sheet(self, tmp_path):
        sch, board, sheets = _hierarchy(tmp_path)
        result = pcb.sync_from_schematic(sch, board)
        assert sorted(result["added_footprints"]) == ["R1", "R10", "R2"]
        assert _parity(board) == []
        paths = {r: str(_footprint(board, r).find_value("path")) for r in ("R1", "R2")}
        assert paths["R1"].startswith(f"/{sheets['left']}/")
        assert paths["R2"].startswith(f"/{sheets['right']}/")
        assert _footprint(board, "R2").find_value("sheetname") == "right"
        assert _footprint(board, "R2").find_value("sheetfile") == "child.kicad_sch"
        assert pcb.sync_from_schematic(sch, board)["changed"] is False

    def test_power_net_of_a_sub_sheet_is_declared(self, tmp_path):
        """KiCad's netlist omits +5V while it connects nothing."""
        sch, board, _ = _hierarchy(tmp_path)
        assert "+5V" in pcb.sync_from_schematic(sch, board)["added_nets"]

    def test_kicads_reused_sheet_demo(self, tmp_path):
        demo = Path("/usr/share/kicad/demos/complex_hierarchy")
        if not demo.is_dir():
            pytest.skip("KiCad demos not installed")
        shutil.copytree(demo, tmp_path, dirs_exist_ok=True)
        sch = str(tmp_path / "complex_hierarchy.kicad_sch")
        board = tmp_path / "complex_hierarchy.kicad_pcb"
        pcb.sync_from_schematic(sch, str(board))
        assert _parity(str(board)) == []
        board.unlink()
        assert len(pcb.sync_from_schematic(sch, str(board))["added_footprints"]) == 68
        assert _parity(str(board)) == []


class TestPlacement:
    def _boxes(self, board):
        return {pcb._get_fp_reference(fp): layout.placed_box(fp)
                for fp in parse_file(board).find_all("footprint")}

    def test_new_parts_are_beside_the_board_and_apart(self, tmp_path):
        """They used to be 10 mm apart in one line, whatever their size."""
        sch, board = str(tmp_path / "p.kicad_sch"), str(tmp_path / "p.kicad_pcb")
        for i in range(12):
            _place(sch, f"J{i + 1}", "x", 25.4 * (i + 1), ("A", "B"),
                   "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" if i % 3 else
                   "TerminalBlock_Phoenix:TerminalBlock_Phoenix_MKDS-1,5-2-5.08_1x02_P5.08mm_Horizontal")
        pcb.set_board_outline(board, [(50, 50), (110, 50), (110, 100), (50, 100)])
        assert len(pcb.sync_from_schematic(sch, board)["added_footprints"]) == 12
        overlaps = [v.message for v in cli.run_drc(board) if v.type == "courtyards_overlap"]
        assert overlaps == []
        boxes = self._boxes(board)
        assert all(b.x0 >= 110 and b.x1 <= 297 and b.y0 >= 0 and b.y1 <= 210 for b in boxes.values())

    def test_groups_stay_together(self, tmp_path):
        sch, board, _ = _hierarchy(tmp_path)
        pcb.sync_from_schematic(sch, board)
        boxes = self._boxes(board)
        assert all(b.x0 >= 0 and b.x1 <= 297 for b in boxes.values())
        assert boxes["R2"].x0 - boxes["R1"].x1 >= layout.GROUP_GAP

    def test_another_side_is_used_when_the_right_is_full(self):
        box = layout.Box(-10, -10, 10, 10)
        page = (297, 210)
        (spot,), fits = layout.place_beside([[box]], layout.Box(100, 20, 290, 100), page)
        assert fits and spot[0][1] - 10 >= 105
        _, fits = layout.place_beside([[box] * 200], layout.Box(10, 10, 290, 200), page)
        assert not fits

    def test_no_new_parts_no_layout(self, design):
        assert "warnings" not in pcb.sync_from_schematic(*design)


def test_legacy_library_arc_keeps_the_board_loadable(tmp_path):
    """KiCad 5 arcs (centre, start, angle) in a KiCad 8 board made it unloadable."""
    lib = tmp_path / "old.pretty"
    lib.mkdir()
    (lib / "ARC.kicad_mod").write_text(
        '(module ARC (layer F.Cu) (tedit 5A02FC95)\n'
        '  (fp_text reference REF** (at 0 2) (layer F.SilkS) (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_text value ARC (at 0 -2) (layer F.Fab) (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_arc (start 0 0) (end 1 0) (angle 90) (layer F.SilkS) (width 0.12))\n'
        '  (pad 1 smd rect (at 0 0) (size 1 1) (layers F.Cu F.Paste F.Mask)))\n')
    (tmp_path / "fp-lib-table").write_text(
        '(fp_lib_table (version 7) (lib (name "old")(type "KiCad")'
        '(uri "${KIPRJMOD}/old.pretty")(options "")(descr "")))')
    board = str(tmp_path / "b.kicad_pcb")
    pcb.place_footprint(board, "old:ARC", "X1", "v", 50, 50)
    found = cli.run_drc(board)  # raises if KiCad can't load it
    if KICAD_MAJOR < 10:  # which finds any footprint this old different
        assert [v.message for v in found if v.type == "lib_footprint_mismatch"] == []
    arc = _footprint(board, "X1").find("fp_arc")
    assert arc.find("end").children[1:] == [0, 1]


def test_result_is_json(design):
    json.dumps(pcb.sync_from_schematic(*design))
