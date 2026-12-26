"""KiCad 10 boards name their nets; everything else here works with numbers."""

import re
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, server
from kicad_mcp.sexp_parser import parse_file, write_file
from tests import board_fixtures as fixtures
from tests.board_fixtures import footprint
from tests.conftest import KICAD_MAJOR, needs_pcbnew

NAMED = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user)
\t)
\t(setup
\t\t(pad_to_mask_clearance 0)
\t)
\t(footprint "Mine:R"
\t\t(layer "F.Cu")
\t\t(uuid "00000000-0000-0000-0000-000000000001")
\t\t(at 10 10)
\t\t(property "Reference" "R1"
\t\t\t(at 0 0 0)
\t\t\t(layer "F.SilkS")
\t\t)
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t\t(net "5")
\t\t\t(uuid "00000000-0000-0000-0000-000000000002")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 2 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t\t(uuid "00000000-0000-0000-0000-000000000003")
\t\t)
\t)
\t(segment
\t\t(start 10 10)
\t\t(end 20 10)
\t\t(width 0.2)
\t\t(layer "F.Cu")
\t\t(net "5")
\t\t(uuid "00000000-0000-0000-0000-000000000004")
\t)
\t(segment
\t\t(start 0 0)
\t\t(end 5 0)
\t\t(width 0.2)
\t\t(layer "F.Cu")
\t\t(uuid "00000000-0000-0000-0000-000000000005")
\t)
\t(zone
\t\t(net "GND")
\t\t(layer "B.Cu")
\t\t(uuid "00000000-0000-0000-0000-000000000006")
\t\t(hatch edge 0.5)
\t\t(connect_pads
\t\t\t(clearance 0.5)
\t\t)
\t\t(min_thickness 0.25)
\t\t(polygon
\t\t\t(pts
\t\t\t\t(xy 0 0) (xy 30 0) (xy 30 20)
\t\t\t)
\t\t)
\t)
)
"""


@pytest.fixture
def named(tmp_path):
    path = tmp_path / "n.kicad_pcb"
    path.write_text(NAMED)
    return str(path)


def test_unchanged_board_comes_back_the_same(named):
    write_file(named, parse_file(named))
    assert Path(named).read_text() == NAMED


def test_reading(named):
    data = pcb.read_pcb(named)
    assert {n.name for n in data.nets} == {"", "5", "GND"}
    assert [t.net_name for t in data.traces] == ["5", ""]
    assert [z.net_name for z in data.zones] == ["GND"]
    assert [p.net_name for p in data.footprints[0].pads] == ["5", ""]


def test_edits_are_written_by_name(named):
    pcb.add_via(named, "NEW", 5, 5)
    pcb.assign_net_to_pad(named, "R1", "2", "GND")
    zone = pcb.read_pcb(named).zones[0].uuid
    server.pcb_set_zone_net(named, zone, "5")
    text = Path(named).read_text()
    assert not re.search(r"\(net \d|net_name", text)
    data = pcb.read_pcb(named)
    assert [v.net_name for v in data.vias] == ["NEW"]
    assert [p.net_name for p in data.footprints[0].pads] == ["5", "GND"]
    assert [z.net_name for z in data.zones] == ["5"]


@needs_pcbnew
def test_board_saved_by_the_installed_kicad(tmp_path):
    path = fixtures.write(tmp_path / "s.kicad_pcb",
                          fixtures.HEADER + footprint("R1", 100, 10, 10) + ")")
    server.pcb_set_board_outline(path, [[0, 0], [40, 0], [40, 30], [0, 30]])
    server.pcb_add_zone(path, "GND", "F.Cu", [[0, 0], [40, 0], [40, 30], [0, 30]])
    server.pcb_add_trace(path, "SIG", "B.Cu", 0.3, [[5, 20], [27, 20]])
    before = pcb.read_pcb(path)
    cli.fill_zones(path)  # saves in the installed version's format
    assert ("(net_name" not in Path(path).read_text()) == (KICAD_MAJOR >= 10)
    pcb.add_trace(path, "SIG", "B.Cu", 0.3, [(27, 20), (27, 25)])
    after = pcb.read_pcb(path)
    assert [t.net_name for t in before.traces + after.traces] == ["SIG"] * 3
    assert [z.net_name for z in after.zones] == ["GND"]
    names = cli._run_pcbnew(
        f"import pcbnew; b = pcbnew.LoadBoard({path!r})\n"
        "print('NETS', sorted(t.GetNetname() for t in b.GetTracks()))")
    assert "NETS ['SIG', 'SIG']" in names
