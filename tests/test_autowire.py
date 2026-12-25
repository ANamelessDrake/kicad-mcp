"""Wires drawn between pins: they may join those two and nothing else."""

import random
import shutil
from pathlib import Path

import pytest

from kicad_mcp import autowire, schematic
from kicad_mcp.schematic import read_schematic
from tests.conftest import needs_kicad_cli, needs_symbol_libs
from tests.schematic_helpers import BAR_PART, add_test_parts, make_design, nets, place

pytestmark = needs_kicad_cli

DEMO = Path("/usr/share/kicad/demos/ecc83/ecc83-pp.kicad_sch")


@pytest.fixture
def sch(tmp_path):
    path = str(tmp_path / "a.kicad_sch")
    add_test_parts(path)
    return path


def merged(before, *pins):
    """The nets expected when the nets of these pins become one."""
    joined = set(pins).union(*(n for n in before if n & set(pins)))
    return sorted([n for n in before if not n & set(pins)] + [joined], key=sorted)


def test_straight_line(sch):
    place(sch, "P1", 25.4, 25.4, rotation=180)  # its line points away from P2
    place(sch, "P2", 50.8, 25.4)
    result = autowire.connect_pins(sch, "P1", "1", "P2", "1")
    assert result["points"] == [[25.4, 25.4], [50.8, 25.4]]
    assert nets(sch) == [{"P1.1", "P2.1"}]


def test_goes_around_a_pin_in_between(sch):
    for name, x in (("P1", 25.4), ("P2", 38.1), ("P3", 50.8)):
        place(sch, name, x, 25.4)
    result = autowire.connect_pins(sch, "P1", "1", "P3", "1")
    assert len(result["points"]) == 4
    assert nets(sch) == [{"P1.1", "P3.1"}]


def test_crosses_a_wire_without_joining_it(sch):
    place(sch, "P1", 25.4, 25.4, rotation=180)
    for name, x, y in (("P2", 50.8, 25.4), ("P3", 38.1, 0), ("P4", 38.1, 63.5)):
        place(sch, name, x, y)
    schematic.add_wire(sch, [(38.1, 0), (38.1, 63.5)])
    result = autowire.connect_pins(sch, "P1", "1", "P2", "1")
    assert result["points"] == [[25.4, 25.4], [50.8, 25.4]]
    assert "junctions_added" not in result
    assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1"}]


def test_no_corner_on_a_wire(sch):
    """Both L-shaped paths have their corner on a slanted wire."""
    place(sch, "P1", 25.4, 25.4, rotation=180)
    for name, x, y in (("P2", 50.8, 50.8), ("P3", 45.72, 20.32), ("P4", 55.88, 30.48),
                       ("P5", 20.32, 45.72), ("P6", 30.48, 55.88)):
        place(sch, name, x, y)
    schematic.add_wires(sch, [[(45.72, 20.32), (55.88, 30.48)], [(20.32, 45.72), (30.48, 55.88)]])
    autowire.connect_pins(sch, "P1", "1", "P2", "1")
    assert nets(sch) == [{"P1.1", "P2.1"}, {"P3.1", "P4.1"}, {"P5.1", "P6.1"}]


def test_goes_around_a_label(sch):
    place(sch, "P1", 25.4, 25.4, rotation=180)
    place(sch, "P2", 50.8, 25.4)
    schematic.add_label(sch, "NET", 38.1, 25.4)
    assert len(autowire.connect_pins(sch, "P1", "1", "P2", "1")["points"]) == 4


def test_pins_already_joined_by_a_wire(sch):
    place(sch, "P1", 25.4, 25.4, rotation=180)
    place(sch, "P2", 50.8, 25.4)
    schematic.add_wire(sch, [(25.4, 25.4), (38.1, 38.1), (50.8, 25.4)])
    before = Path(sch).read_text()
    assert autowire.connect_pins(sch, "P1", "1", "P2", "1") == {
        "connected": True, "points": [], "uuids": []}
    assert Path(sch).read_text() == before


def test_does_not_run_along_a_wire_or_through_a_label(sch):
    for name, x, y in (("P1", 25.4, 25.4), ("P2", 63.5, 25.4)):
        place(sch, name, x, y)
    schematic.add_wire(sch, [(30.48, 25.4), (45.72, 25.4)])
    schematic.add_label(sch, "NET", 55.88, 24.13)
    schematic.add_label(sch, "NET", 45.72, 25.4)
    place(sch, "P3", 30.48, 25.4)
    autowire.connect_pins(sch, "P1", "1", "P2", "1")
    assert nets(sch) == [{"P1.1", "P2.1"}]


def test_boxed_in_pin_gets_label_suggestions(sch):
    place(sch, "B1", 25.4, 25.4, BAR_PART)
    place(sch, "P9", 76.2, 25.4)
    x, y = 30.48, 25.4
    for i, (dx, dy) in enumerate(((1.27, 0), (0, 1.27), (0, -1.27), (-1.27, 0))):
        place(sch, f"P{i + 1}", x + dx, y + dy)
    before = Path(sch).read_text()
    result = autowire.connect_pins(sch, "B1", "2", "P9", "1")
    assert result["connected"] is False
    assert result["suggested_labels"][0] == {"x": x, "y": y, "rotation": 0}
    assert Path(sch).read_text() == before


def test_off_grid_pins(sch):
    schematic.add_lib_symbol(sch, "T:OFF", [{"number": "1", "x": 0.5, "y": 0.3}])
    place(sch, "X1", 25.4, 25.4, "T:OFF")
    place(sch, "P1", 50.8, 38.1)
    autowire.connect_pins(sch, "X1", "1", "P1", "1")
    assert nets(sch) == [{"P1.1", "X1.1"}]


@needs_symbol_libs
def test_pin_names_and_errors(sch):
    place(sch, "U1", 50.8, 50.8, "Amplifier_Operational:LM358", unit=1)
    place(sch, "P1", 101.6, 50.8)
    assert autowire.connect_pins(sch, "P1", "1", "U1", "+")["connected"]
    assert nets(sch) == [{"P1.1", "U1.3"}]
    with pytest.raises(ValueError, match="no pin '8'"):
        autowire.connect_pins(sch, "P1", "1", "U1", "8")
    with pytest.raises(ValueError, match="No symbol"):
        autowire.connect_pins(sch, "P1", "1", "U7", "8")


def test_goes_around_a_sheet(tmp_path):
    root, _ = make_design(tmp_path)
    place(root, "P1", 88.9, 68.58)
    place(root, "P2", 139.7, 58.42)
    result = autowire.connect_pins(root, "P1", "1", "P2", "1")
    assert nets(root) == [{"P1.1", "P2.1"}]
    for (x1, y1), (x2, y2) in zip(result["points"], result["points"][1:]):
        for top in (50.8, 76.2):
            assert not (min(x1, x2) < 127 and max(x1, x2) > 101.6
                        and min(y1, y2) < top + 12.7 and max(y1, y2) > top)


@pytest.mark.skipif(not DEMO.exists(), reason="KiCad demos not installed")
def test_on_a_real_schematic(tmp_path):
    """Each new wire merges two nets; every other net stays as it was."""
    path = str(tmp_path / DEMO.name)
    shutil.copyfile(DEMO, path)
    pins = [
        (s.reference, p.number) for s in read_schematic(path).symbols
        for p in s.pins if not s.reference.startswith("#")
    ]
    chooser = random.Random(8)
    drawn = 0
    for _ in range(8):
        a, b = chooser.sample(pins, 2)
        before = nets(path)
        if autowire.connect_pins(path, *a, *b)["connected"]:
            drawn += 1
            assert nets(path) == merged(before, ".".join(a), ".".join(b)), (a, b)
        else:
            assert nets(path) == before
    assert drawn >= 4
