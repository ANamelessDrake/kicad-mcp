"""Boards saved by KiCad 5, which called footprints modules."""

import json
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, server
from kicad_mcp.sexp_parser import parse_file
from tests.conftest import needs_kicad_cli, needs_pcbnew

KICAD5 = """(kicad_pcb (version 20171130) (host pcbnew 5.1.9)
  (general (thickness 1.6) (drawings 4) (tracks 1) (zones 0) (modules 2) (nets 2))
  (page A4)
  (layers (0 F.Cu signal) (31 B.Cu signal) (36 B.SilkS user) (37 F.SilkS user)
    (38 B.Mask user) (39 F.Mask user) (44 Edge.Cuts user))
  (setup (last_trace_width 0.25) (trace_clearance 0.2) (via_size 0.8) (via_drill 0.4))
  (net 0 "")
  (net 1 GND)
  (net_class Default "" (clearance 0.2) (trace_width 0.25) (via_dia 0.8) (via_drill 0.4)
    (uvia_dia 0.3) (uvia_drill 0.1))
  (net_class Power "" (clearance 0.3) (trace_width 0.7) (via_dia 0.9) (via_drill 0.4)
    (uvia_dia 0.3) (uvia_drill 0.1) (add_net GND))
  (module Mine:R (layer F.Cu) (tedit 5B301BBD) (tstamp 5F0A0001) (at 10 10 90)
    (fp_text reference R1 (at 0 -2) (layer F.SilkS) (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value 1k (at 0 2) (layer F.Fab) (effects (font (size 1 1) (thickness 0.15))))
    (pad 1 smd rect (at -1 0 90) (size 1 1) (layers F.Cu F.Mask) (net 1 GND)))
  (module Mine:R (layer F.Cu) (tedit 5B301BBD) (tstamp 5F0A0002) (at 20 10)
    (fp_text reference R2 (at 0 -2) (layer F.SilkS) (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value 2k (at 0 2) (layer F.Fab) (effects (font (size 1 1) (thickness 0.15))))
    (pad 1 smd rect (at -1 0) (size 1 1) (layers F.Cu F.Mask) (net 1 GND)))
  (gr_line (start 0 0) (end 30 0) (layer Edge.Cuts) (width 0.1))
  (gr_line (start 30 0) (end 30 20) (layer Edge.Cuts) (width 0.1))
  (gr_line (start 30 20) (end 0 20) (layer Edge.Cuts) (width 0.1))
  (gr_line (start 0 20) (end 0 0) (layer Edge.Cuts) (width 0.1))
  (segment (start 10 11) (end 19 10) (width 0.7) (layer F.Cu) (net 1))
)
"""


@pytest.fixture
def old(tmp_path):
    path = tmp_path / "old.kicad_pcb"
    path.write_text(KICAD5)
    return str(path)


def test_other_tools_say_what_to_do(old):
    """They used to report a board without any footprints."""
    for use in (lambda: server.pcb_read(old), lambda: pcb.move_footprint(old, "R1", 1, 1),
                lambda: server.pcb_list_footprints(old)):
        with pytest.raises(ValueError, match="pcb_upgrade_format"):
            use()
    assert Path(old).read_text() == KICAD5


@needs_pcbnew
@needs_kicad_cli
def test_converted_board_is_complete(old):
    result = server.pcb_upgrade_format(old)
    assert result["converted"] and result["from_version"] == "20171130"
    assert int(result["to_version"]) >= 20240108 and result["footprints"] == 2
    data = pcb.read_pcb(old)
    assert sorted((f.reference, f.value, f.position.x, f.rotation) for f in data.footprints) == [
        ("R1", "1k", 10, 90), ("R2", "2k", 20, 0)]
    assert [t.net_name for t in data.traces] == ["GND"]
    settings = json.loads(Path(old).with_suffix(".kicad_pro").read_text())["net_settings"]
    assert {c["name"]: c["track_width"] for c in settings["classes"]}["Power"] == 0.7
    pcb.move_footprint(old, "R1", 12, 10)
    assert cli.run_drc(old) is not None  # KiCad loads it


@needs_pcbnew
def test_current_board_is_left_alone(old):
    server.pcb_upgrade_format(old)
    before = Path(old).read_bytes()
    result = server.pcb_upgrade_format(old)
    assert not result["converted"] and result["footprints"] == 2
    assert Path(old).read_bytes() == before
    assert parse_file(old).find_all("footprint")
