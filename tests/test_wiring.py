"""Wires, junctions and what KiCad connects: checked against kicad-cli's netlist."""

import pytest

from kicad_mcp import schematic
from kicad_mcp.schematic import read_schematic
from kicad_mcp.sexp_parser import parse, parse_file, write_file
from kicad_mcp.wiring import insert_item, new_junction, key
from tests.conftest import KICAD_MAJOR, needs_kicad_cli
from tests.schematic_helpers import BAR_PART, add_test_parts, nets, place

pytestmark = needs_kicad_cli

G = 2.54  # grid step used for all positions below


@pytest.fixture
def sch(tmp_path):
    path = str(tmp_path / "w.kicad_sch")
    add_test_parts(path)
    return path


def points(path, *places):
    for name, x, y in places:
        place(path, name, x * G, y * G)


def wire(path, *path_points):
    return schematic.add_wires(path, [[(x * G, y * G) for x, y in path_points]])


def junctions(path):
    return sorted((round(j.position.x / G, 3), round(j.position.y / G, 3))
                  for j in read_schematic(path).junctions)


def segments(path):
    return sorted(tuple(sorted((round(p.x / G, 3), round(p.y / G, 3)) for p in w.points))
                  for w in read_schematic(path).wires)


class TestConnecting:
    def test_t_from_a_wire_end_on_a_wire(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20))
        wire(sch, (10, 10), (20, 10))
        result = wire(sch, (15, 20), (15, 10))
        assert result["junctions_added"] == [{"x": 15 * G, "y": 10 * G}]
        assert result["pins"] == [{"reference": "P3", "pin": "1"}]
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}]

    def test_t_from_a_wire_over_a_wire_end(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20))
        wire(sch, (15, 20), (15, 10))
        result = wire(sch, (10, 10), (20, 10))
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}]
        assert len(result["wires"][0]) == 2
        assert set(result["wires"][0]) <= {w.uuid for w in read_schematic(sch).wires}

    def test_crossing_wires_stay_apart(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 5), ("P4", 15, 15))
        wire(sch, (10, 10), (20, 10))
        assert "junctions_added" not in wire(sch, (15, 5), (15, 15))
        if KICAD_MAJOR < 9:
            assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1"}]
        else:  # later versions leave parts of it unconnected or mix them up
            assert nets(sch) != [{"P1.1", "P2.1", "P3.1", "P4.1"}]
        assert len(segments(sch)) == 2

    def test_junction_joins_a_crossing(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 5), ("P4", 15, 15))
        wire(sch, (10, 10), (20, 10))
        wire(sch, (15, 5), (15, 15))
        result = schematic.add_junction(sch, 15 * G, 10 * G)
        assert result["created"]
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1", "P4.1"}]
        assert schematic.add_junction(sch, 15 * G, 10 * G) == {**result, "created": False}

    def test_junction_dot_alone_does_not_connect(self, sch):
        """The KiCad behaviour that makes splitting the wires necessary."""
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 5), ("P4", 15, 15))
        wire(sch, (10, 10), (20, 10))
        wire(sch, (15, 5), (15, 15))
        root = parse_file(sch)
        insert_item(root, new_junction(key(15 * G, 10 * G)))
        write_file(sch, root)
        if KICAD_MAJOR < 9:
            assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1"}]
        else:  # later versions leave parts of it unconnected or mix them up
            assert nets(sch) != [{"P1.1", "P2.1", "P3.1", "P4.1"}]

    def test_junction_needs_something_to_join(self, sch):
        wire(sch, (10, 10), (20, 10))
        with pytest.raises(ValueError, match="at least two"):
            schematic.add_junction(sch, 15 * G, 10 * G)

    def test_wire_over_a_pin(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 10))
        result = wire(sch, (10, 10), (20, 10))
        assert {"reference": "P3", "pin": "1"} in result["pins"]
        assert junctions(sch) == [(15, 10)]
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}]

    def test_symbol_placed_on_a_wire(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10))
        wire(sch, (10, 10), (20, 10))
        result = place(sch, "P3", 15 * G, 10 * G)
        assert result["junctions_added"] == [{"x": 15 * G, "y": 10 * G}]
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}]

    def test_overlapping_wires_become_one_run(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 25, 10))
        wire(sch, (10, 10), (20, 10))
        result = wire(sch, (15, 10), (25, 10))
        assert nets(sch) == [{"P1.1", "P2.1"}]
        assert junctions(sch) == []
        assert segments(sch) == [((10, 10), (15, 10)), ((15, 10), (20, 10)), ((20, 10), (25, 10))]
        assert set(result["wires"][0]) <= {w.uuid for w in read_schematic(sch).wires}

    def test_corner_needs_no_junction(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 20))
        result = wire(sch, (10, 10), (20, 10), (20, 20))
        assert "junctions_added" not in result and "open_ends" not in result
        assert nets(sch) == [{"P1.1", "P2.1"}]

    def test_open_ends_are_reported(self, sch):
        points(sch, ("P1", 10, 10))
        assert wire(sch, (10, 10), (20, 10))["open_ends"] == [{"x": 20 * G, "y": 10 * G}]

    def test_diagonal_wire(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 20), ("P3", 15, 20))
        wire(sch, (10, 10), (20, 20))
        wire(sch, (15, 20), (15, 15))
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}]

    def test_repair_file_without_junctions(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20), ("P4", 12, 5), ("P5", 12, 15))
        wire(sch, (10, 10), (20, 10))
        root = parse_file(sch)
        for x1, y1, x2, y2 in ((15, 10, 15, 20), (12, 5, 12, 15)):
            insert_item(root, parse(
                f"(wire (pts (xy {x1 * G} {y1 * G}) (xy {x2 * G} {y2 * G})) "
                f'(stroke (width 0) (type default)) (uuid "{x1}"))'))
        write_file(sch, root)
        assert nets(sch) == [{"P1.1", "P2.1"}, {"P4.1", "P5.1"}]
        result = schematic.add_missing_junctions(sch)
        assert result == {"junctions_added": [{"x": 15 * G, "y": 10 * G}], "wires_split": 1}
        assert nets(sch) == [{"P1.1", "P2.1", "P3.1"}, {"P4.1", "P5.1"}]
        content = open(sch).read()
        assert schematic.add_missing_junctions(sch) == {"junctions_added": [], "wires_split": 0}
        assert open(sch).read() == content

    def test_bus_junction(self, sch):
        root = parse_file(sch)
        for x1, y1, x2, y2 in ((10, 10, 20, 10), (15, 10, 15, 20)):
            insert_item(root, parse(
                f"(bus (pts (xy {x1 * G} {y1 * G}) (xy {x2 * G} {y2 * G})) "
                f'(stroke (width 0) (type default)) (uuid "{x1}"))'))
        write_file(sch, root)
        assert schematic.add_missing_junctions(sch)["wires_split"] == 1
        assert len(read_schematic(sch).buses) == 3

    def test_wire_ending_on_a_bus_is_not_connected_to_it(self, sch):
        root = parse_file(sch)
        insert_item(root, parse(
            f"(bus (pts (xy {10 * G} {10 * G}) (xy {20 * G} {10 * G})) "
            '(stroke (width 0) (type default)) (uuid "b"))'))
        write_file(sch, root)
        assert "junctions_added" not in wire(sch, (15, 10), (15, 20))
        assert len(read_schematic(sch).buses) == 1


class TestDeleting:
    def _t(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20))
        original = wire(sch, (10, 10), (20, 10))["wires"][0][0]
        branch = wire(sch, (15, 20), (15, 10))["wires"][0][0]
        return original, branch

    def test_branch_takes_its_junction_along(self, sch):
        original, branch = self._t(sch)
        result = schematic.delete_items(sch, [branch])
        assert result == {"found": [True], "junctions_removed": [{"x": 15 * G, "y": 10 * G}]}
        assert segments(sch) == [((10, 10), (20, 10))]
        assert read_schematic(sch).wires[0].uuid == original
        assert nets(sch) == [{"P1.1", "P2.1"}]

    def test_junction_disconnects(self, sch):
        self._t(sch)
        dot = read_schematic(sch).junctions[0].uuid
        result = schematic.delete_items(sch, [dot])
        assert result["open_ends"] == [{"x": 15 * G, "y": 10 * G}]
        assert nets(sch) == [{"P1.1", "P2.1"}]

    def test_crossing_junction_restores_the_crossing(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 5), ("P4", 15, 15))
        wire(sch, (10, 10), (20, 10))
        wire(sch, (15, 5), (15, 15))
        dot = schematic.add_junction(sch, 15 * G, 10 * G)["uuid"]
        schematic.delete_items(sch, [dot])
        if KICAD_MAJOR < 9:
            assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1"}]
        else:  # later versions leave parts of it unconnected or mix them up
            assert nets(sch) != [{"P1.1", "P2.1", "P3.1", "P4.1"}]

    def test_open_ends_after_removing_a_part(self, sch):
        points(sch, ("P1", 10, 10))
        uuid = place(sch, "P2", 20 * G, 10 * G)["uuids"][0]
        wire(sch, (10, 10), (20, 10))
        assert schematic.delete_items(sch, [uuid])["open_ends"] == [{"x": 20 * G, "y": 10 * G}]

    def test_junction_still_needed_is_kept(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20), ("P4", 15, 5))
        wire(sch, (10, 10), (20, 10))
        branch = wire(sch, (15, 20), (15, 10))["wires"][0][0]
        wire(sch, (15, 5), (15, 10))
        assert "junctions_removed" not in schematic.delete_items(sch, [branch])
        assert nets(sch) == [{"P1.1", "P2.1", "P4.1"}]


class TestMoving:
    def test_leaves_and_joins(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 10), ("P4", 10, 30), ("P5", 20, 30))
        wire(sch, (10, 10), (20, 10))
        wire(sch, (10, 30), (20, 30))
        result = schematic.relocate_symbol(sch, "P3", 15 * G, 30 * G)
        assert result == {
            "moved": True,
            "disconnected_pins": [{"pin": "1", "x": 15 * G, "y": 10 * G}],
            "junctions_removed": [{"x": 15 * G, "y": 10 * G}],
            "junctions_added": [{"x": 15 * G, "y": 30 * G}],
        }
        assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1", "P5.1"}]

    def test_turning_round_reports_swapped_pins(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10))
        place(sch, "B1", 15 * G, 10 * G, BAR_PART)
        wire(sch, (10, 10), (13, 10))
        wire(sch, (17, 10), (20, 10))
        assert nets(sch) == [{"B1.1", "P1.1"}, {"B1.2", "P2.1"}]
        result = schematic.relocate_symbol(sch, "B1", 15 * G, 10 * G, 180)
        assert [p["pin"] for p in result["disconnected_pins"]] == ["1", "2"]
        assert nets(sch) == [{"B1.1", "P2.1"}, {"B1.2", "P1.1"}]

    def test_moving_nowhere_disconnects_nothing(self, sch):
        points(sch, ("P1", 10, 10), ("P2", 20, 10))
        wire(sch, (10, 10), (20, 10))
        assert schematic.relocate_symbol(sch, "P1", 10 * G, 10 * G) == {"moved": True}


def test_dot_where_three_wire_ends_meet(sch):
    points(sch, ("P1", 10, 10), ("P2", 20, 10), ("P3", 15, 20))
    schematic.add_wires(sch, [[(a * G, b * G), (15 * G, 10 * G)]
                              for a, b in ((10, 10), (20, 10), (15, 20))])
    assert junctions(sch) == [(15, 10)]
