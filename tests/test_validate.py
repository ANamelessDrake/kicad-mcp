"""Tests that impossible values are rejected before a file is touched."""

import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, project, schematic
from kicad_mcp.sexp_parser import parse_file
from tests.conftest import (
    KICAD_CLI,
    needs_footprint_libs,
    needs_kicad_cli,
    needs_pcbnew,
    needs_symbol_libs,
)

FIXTURES = Path(__file__).parent / "fixtures"
R0603 = "Resistor_SMD:R_0603_1608Metric"


@pytest.fixture
def board(tmp_path):
    return str(shutil.copy(FIXTURES / "simple.kicad_pcb", tmp_path / "b.kicad_pcb"))


@pytest.fixture
def sch(tmp_path):
    return str(shutil.copy(FIXTURES / "simple.kicad_sch", tmp_path / "s.kicad_sch"))


def _pcbnew(script):
    return cli._run_pcbnew("import pcbnew\n" + script)


BAD_BOARD_CALLS = {
    "via nan": lambda p: pcb.add_via(p, "GND", math.nan, 1),
    "via inf": lambda p: pcb.add_via(p, "GND", 1, math.inf),
    "via out of range": lambda p: pcb.add_via(p, "GND", 5000, 1),
    "via zero size": lambda p: pcb.add_via(p, "GND", 1, 1, 0, 0),
    "via negative drill": lambda p: pcb.add_via(p, "GND", 1, 1, 0.8, -0.4),
    "via drill over size": lambda p: pcb.add_via(p, "GND", 1, 1, 0.3, 0.8),
    "via drill equals size": lambda p: pcb.add_via(p, "GND", 1, 1, 0.8, 0.8),
    "trace negative width": lambda p: pcb.add_trace(p, "GND", "F.Cu", -1, [(0, 0), (1, 1)]),
    "trace nan width": lambda p: pcb.add_trace(p, "GND", "F.Cu", math.nan, [(0, 0), (1, 1)]),
    "trace nan point": lambda p: pcb.add_trace(p, "GND", "F.Cu", 1, [(0, 0), (1, math.nan)]),
    "trace short point": lambda p: pcb.add_trace(p, "GND", "F.Cu", 1, [[0, 0], [1]]),
    "trace long point": lambda p: pcb.add_trace(p, "GND", "F.Cu", 1, [[0, 0], [1, 2, 3]]),
    "trace one point": lambda p: pcb.add_trace(p, "GND", "F.Cu", 1, [(0, 0)]),
    "trace no length": lambda p: pcb.add_trace(p, "GND", "F.Cu", 1, [(1, 1), (1, 1)]),
    "zone two points": lambda p: pcb.add_zone(p, "GND", "F.Cu", [(0, 0), (1, 1)]),
    "zone inf": lambda p: pcb.add_zone(p, "GND", "F.Cu", [(0, 0), (1, 1), (math.inf, 0)]),
    "zone nan clearance": lambda p: pcb.add_zone(
        p, "GND", "F.Cu", [(0, 0), (1, 1), (0, 1)], clearance=math.nan),
    "zone negative clearance": lambda p: pcb.add_zone(
        p, "GND", "F.Cu", [(0, 0), (1, 1), (0, 1)], clearance=-0.1),
    "zone fractional priority": lambda p: pcb.add_zone(
        p, "GND", "F.Cu", [(0, 0), (1, 1), (0, 1)], priority=1.5),
    "outline nan": lambda p: pcb.set_board_outline(p, [(0, 0), (1, 1), (math.nan, 0)]),
    "place nan": lambda p: pcb.place_footprint(p, R0603, "R9", "x", math.nan, 0),
    "place nan rotation": lambda p: pcb.place_footprint(p, R0603, "R9", "x", 0, 0, math.nan),
    "move nan": lambda p: pcb.move_footprint(p, "R1", 0, math.nan),
    "move nan rotation": lambda p: pcb.move_footprint(p, "R1", 0, 0, math.nan),
    "hole zero drill": lambda p: pcb.add_mounting_hole(p, 1, 1, 0),
    "hole pad under drill": lambda p: pcb.add_mounting_hole(p, 1, 1, 3.2, 3),
    "array zero count": lambda p: pcb.place_footprint_array(p, R0603, "R", "x", 0),
    "array zero columns": lambda p: pcb.place_footprint_array(
        p, R0603, "R", "x", 2, start_index=8, columns=0),
    "array nan spacing": lambda p: pcb.place_footprint_array(
        p, R0603, "R", "x", 2, start_index=8, spacing_x=math.nan),
    "array zero radius": lambda p: pcb.place_footprint_array(
        p, R0603, "R", "x", 2, "circular", start_index=8, radius=0),
}


@needs_footprint_libs
@pytest.mark.parametrize("call", BAD_BOARD_CALLS.values(), ids=BAD_BOARD_CALLS.keys())
def test_bad_board_value_is_rejected(board, call):
    before = Path(board).read_bytes()
    with pytest.raises(ValueError):
        call(board)
    assert Path(board).read_bytes() == before


BAD_SCHEMATIC_CALLS = {
    "label nan": lambda p: schematic.add_label(p, "A", math.nan, 0),
    "label nan unsnapped": lambda p: schematic.add_label(p, "A", math.nan, 0, snap=False),
    "wire inf": lambda p: schematic.add_wire(p, [(0, 0), (math.inf, 0)]),
    "wire short point": lambda p: schematic.add_wire(p, [[0, 0], [1]]),
    "no connect out of range": lambda p: schematic.add_no_connect(p, 1e6, 0),
    "batch missing key": lambda p: schematic.add_labels_batch(p, [{"name": "A", "x": 1}]),
    "batch nan": lambda p: schematic.add_no_connects_batch(p, [{"x": 1, "y": math.nan}]),
    "lib pin nan": lambda p: schematic.add_lib_symbol(p, "T:X", [{"number": "1", "x": math.nan}]),
    "lib rectangle nan": lambda p: schematic.add_lib_symbol(
        p, "T:X", [{"number": "1"}], {"x1": math.nan}),
}


@pytest.mark.parametrize("call", BAD_SCHEMATIC_CALLS.values(), ids=BAD_SCHEMATIC_CALLS.keys())
def test_bad_schematic_value_is_rejected(sch, call):
    before = Path(sch).read_bytes()
    with pytest.raises(ValueError):
        call(sch)
    assert Path(sch).read_bytes() == before


@needs_pcbnew
def test_coordinate_limit_is_kicads(board, tmp_path):
    """At the limit KiCad keeps a position exactly; just beyond, it clamps silently."""
    pcb.add_via(board, "GND", 2147, -2147)
    out = _pcbnew(f"print([v.GetPosition() for v in pcbnew.LoadBoard({board!r}).GetTracks()])")
    assert "(2147000000, -2147000000)" in out


class TestLayers:
    @pytest.mark.parametrize("layer", ["Bogus.Cu", "In1.Cu", "F.SilkS", "f.cu", ""])
    def test_layer_must_be_enabled_copper(self, board, layer):
        before = Path(board).read_bytes()
        for add in (lambda: pcb.add_trace(board, "GND", layer, 0.2, [(0, 0), (1, 1)]),
                    lambda: pcb.add_zone(board, "GND", layer, [(0, 0), (1, 1), (0, 1)])):
            with pytest.raises(ValueError, match=r"Valid layers: F\.Cu, B\.Cu"):
                add()
        assert Path(board).read_bytes() == before

    @needs_pcbnew
    def test_inner_and_renamed_layers(self, board):
        """The layer table here is written by KiCad itself."""
        _pcbnew(
            f"b = pcbnew.LoadBoard({board!r})\nb.SetCopperLayerCount(4)\n"
            f"b.SetLayerName(pcbnew.F_Cu, 'top_copper')\nb.Save({board!r})"
        )
        assert '(0 "F.Cu" signal "top_copper")' in Path(board).read_text()
        with pytest.raises(ValueError, match=r"'top_copper' is this board's own name for F\.Cu"):
            pcb.add_trace(board, "GND", "top_copper", 0.2, [(0, 0), (1, 1)])
        for layer in ("F.Cu", "In2.Cu"):
            pcb.add_trace(board, "GND", layer, 0.3, [(0, 0), (1, 1)])
        out = _pcbnew(
            f"b = pcbnew.LoadBoard({board!r})\n"
            "print(sorted(pcbnew.LayerName(t.GetLayer()) for t in b.GetTracks() if t.GetWidth() == 300000))"
        )
        assert out.strip() == "['F.Cu', 'In2.Cu']"


@needs_symbol_libs
class TestSchematicRotation:
    @pytest.mark.parametrize("given,stored", [(-90, 270), (360, 0), (450, 90), (180.0, 180)])
    def test_normalized(self, sch, given, stored):
        schematic.place_symbol(sch, "Device:R", "R9", "1k", "", 0, 0, given)
        schematic.add_power_symbol(sch, "GND", 25.4, 0, given)
        schematic.add_label(sch, "LBL", 0, 25.4, given)
        schematic.add_global_label(sch, "GLB", 25.4, 25.4, given)
        data = schematic.read_schematic(sch)
        placed = data.symbols[-2:] + [lb for lb in data.labels if lb.name in ("LBL", "GLB")]
        assert [item.rotation for item in placed] == [stored] * 4
        schematic.move_symbol(sch, "R9", 0, 0, 0)
        schematic.move_symbol(sch, "R9", 0, 0, given)
        moved = next(s for s in schematic.read_schematic(sch).symbols if s.reference == "R9")
        assert moved.rotation == stored

    def test_other_angles_are_rejected(self, sch):
        before = Path(sch).read_bytes()
        for call in (
            lambda: schematic.place_symbol(sch, "Device:R", "R9", "1k", "", 0, 0, 45),
            lambda: schematic.add_power_symbol(sch, "GND", 0, 0, 45),
            lambda: schematic.add_label(sch, "A", 0, 0, 45),
            lambda: schematic.add_labels_batch(sch, [{"name": "A", "x": 0, "y": 0, "rotation": 1}]),
            lambda: schematic.add_global_label(sch, "A", 0, 0, math.nan),
            lambda: schematic.move_symbol(sch, "R1", 0, 0, 45),
        ):
            with pytest.raises(ValueError, match="rotation"):
                call()
        assert Path(sch).read_bytes() == before

    @needs_kicad_cli
    @pytest.mark.parametrize("rotation", [-90, 360, 450])
    def test_kicad_loads_the_result(self, tmp_path, rotation):
        path = str(tmp_path / "r.kicad_sch")
        schematic.place_symbol(path, "Device:R", "R1", "1k", "", 50.8, 50.8, rotation)
        cli.export_netlist(path, str(tmp_path / "r.net"))

    @needs_kicad_cli
    @pytest.mark.parametrize("add", [schematic.add_label, schematic.add_global_label])
    def test_text_extends_the_way_the_label_points(self, tmp_path, add):
        """KiCad must draw a label at 180 on the other side of its anchor than one at 0."""
        extents = {}
        for rotation in (0, 180):
            path = str(tmp_path / f"r{rotation}.kicad_sch")
            schematic.add_lib_symbol(path, "T:X", [{"number": "1"}])
            add(path, "LONGNAME", 101.6, 101.6, rotation)
            subprocess.run([KICAD_CLI, "sch", "export", "svg", "-e", "-o", str(tmp_path), path],
                           check=True, capture_output=True)
            svg = Path(path).with_suffix(".svg").read_text()
            xs = [float(x) for x in re.findall(r"[ML]\s?(-?[\d.]+)[ ,]", svg)]
            extents[rotation] = (min(xs), max(xs))
        assert extents[0][0] > 100 and extents[0][1] > 105
        assert extents[180][0] < 98 and extents[180][1] < 103


class TestProjectValues:
    @pytest.fixture
    def pro(self, tmp_path):
        path = tmp_path / "p.kicad_pro"
        path.write_text(json.dumps({"board": {"design_settings": {"rules": {}}}}))
        return str(path)

    @pytest.mark.parametrize("value", [math.nan, math.inf, 0, -1])
    def test_net_class_sizes(self, pro, value):
        before = Path(pro).read_bytes()
        with pytest.raises(ValueError):
            project.set_net_class(pro, "Power", track_width=value)
        assert Path(pro).read_bytes() == before

    @pytest.mark.parametrize("rules", [
        {"min_clearance": math.nan}, {"min_clearance": -0.1}, {"min_clearance": 26},
        {"min_resolved_spokes": 1.5}, {"min_track_width": 0.2, "min_hole_to_hole": 11},
    ])
    def test_design_rules(self, pro, rules):
        before = Path(pro).read_bytes()
        with pytest.raises(ValueError):
            project.set_design_rules(pro, rules)
        assert Path(pro).read_bytes() == before

    @needs_pcbnew
    def test_accepted_rules_reach_kicad(self, board):
        pro = Path(board).with_suffix(".kicad_pro")
        pro.write_text(json.dumps({"board": {"design_settings": {"rules": {}}}}))
        project.set_design_rules(
            str(pro), {"min_clearance": 25, "min_hole_to_hole": 10, "min_resolved_spokes": 3.0})
        out = _pcbnew(
            f"s = pcbnew.LoadBoard({board!r}).GetDesignSettings()\n"
            "print(s.m_MinClearance, s.m_HoleToHoleMin, s.m_MinResolvedSpokes)"
        )
        assert out.split() == ["25000000", "10000000", "3"]

    def test_unrelated_file_is_refused(self, tmp_path):
        (tmp_path / "notes.kicad_pro").write_text("{}")
        with pytest.raises(ValueError, match="Not a project file"):
            project.set_design_rules(str(tmp_path / "notes.txt"), {"min_clearance": 1})


def test_round_trip_is_unchanged_by_a_no_op_edit(board):
    """A board in KiCad's own layout keeps every byte when an edit is undone."""
    pcb.add_via(board, "GND", 1, 1)
    before = Path(board).read_bytes()
    via = pcb.add_via(board, "GND", 2, 2)
    pcb.delete_elements_batch(board, [via], "via")
    assert Path(board).read_bytes() == before
    assert parse_file(board).tag == "kicad_pcb"
    assert os.listdir(Path(board).parent) == ["b.kicad_pcb"]
