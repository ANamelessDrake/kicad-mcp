"""Drawing, zones, batches, placement and stitching, checked by KiCad."""

import math
from collections import Counter
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, server
from kicad_mcp.sexp_parser import parse_file
from tests import board_fixtures as fixtures
from tests.board_fixtures import footprint, uid
from tests.conftest import needs_kicad_cli, needs_pcbnew
from tests.pcbnew_dump import pcbnew_dump

STICKHUB = Path("/usr/share/kicad/demos/stickhub/StickHub.kicad_pcb")
SQUARE = [[0, 0], [40, 0], [40, 30], [0, 30]]


@pytest.fixture
def board(tmp_path):
    return fixtures.write(tmp_path / "b.kicad_pcb")


@pytest.fixture
def empty(tmp_path):
    return fixtures.write(tmp_path / "e.kicad_pcb", fixtures.HEADER + ")\n")


def found_by_drc(path):
    """Kinds of violation, and proof that KiCad loads the board."""
    return Counter(v.type for v in cli.run_drc(path))


def kicad(path, expression):
    """Evaluate an expression on the board in KiCad."""
    return eval(cli._run_pcbnew(  # noqa: S307 (our own output)
        f"import pcbnew; board = pcbnew.LoadBoard({path!r})\nprint('OUT' + repr({expression}))"
    ).rpartition("OUT")[2])


# ── Outline ─────────────────────────────────────────────────────────────────


@needs_pcbnew
@needs_kicad_cli
@pytest.mark.parametrize("outline,area", [
    ({"outline_points": SQUARE}, 1200),
    ({"outline_points": SQUARE, "corner_radius": 3}, 1200 - (4 - math.pi) * 9),
    # Rounded into a stadium: the short edges disappear entirely
    ({"outline_points": SQUARE, "corner_radius": 15}, 300 + math.pi * 225),
    # A concave corner, and one that isn't square
    ({"outline_points": [[0, 0], [40, 0], [40, 30], [20, 10], [0, 30]], "corner_radius": 2}, None),
    ({"circle": [20, 15, 14]}, math.pi * 196),
])
def test_outline_shapes(tmp_path, outline, area):
    path = str(tmp_path / "o.kicad_pcb")
    assert server.pcb_set_board_outline(path, **outline) == {"success": True}
    dump = pcbnew_dump(path)
    assert dump["outline_ok"] and (dump["outlines"], dump["cutouts"]) == (1, 0)
    if area:
        assert dump["outline_area"] == pytest.approx(area, rel=1e-3)
    assert not found_by_drc(path)["invalid_outline"]


@needs_pcbnew
@needs_kicad_cli
def test_outline_with_cutouts(tmp_path):
    path = str(tmp_path / "o.kicad_pcb")
    slot = {"points": [[5, 5], [15, 5], [15, 9], [5, 9]], "corner_radius": 2}
    server.pcb_set_board_outline(path, SQUARE, 3, cutouts=[slot, {"circle": [30, 15, 4]}])
    added = server.pcb_add_board_cutouts(path, [{"circle": [20, 22, 2]}])["uuids"]
    dump = pcbnew_dump(path)
    assert (dump["outlines"], dump["cutouts"]) == (1, 3)
    assert dump["outline_area"] == pytest.approx(
        1200 - (4 - math.pi) * 9 - (24 + math.pi * 4) - math.pi * 16 - math.pi * 4, rel=1e-3)
    assert not found_by_drc(path)["invalid_outline"]
    assert len(server.pcb_read(path)["board_cutouts"]) == 3

    assert server.pcb_delete_graphics(path, added[0])["deleted_count"] == 1
    assert pcbnew_dump(path)["cutouts"] == 2


def test_setting_the_outline_keeps_other_layers(board):
    before = server.pcb_read(board, sections=["graphics", "footprints"])
    server.pcb_set_board_outline(board, SQUARE)
    after = server.pcb_read(board, sections=["graphics", "footprints"])
    assert after["footprints"] == before["footprints"]
    kept = [g for g in before["graphics"] if g["layer"] != "Edge.Cuts"]
    assert [g for g in after["graphics"] if g["layer"] != "Edge.Cuts"] == kept
    assert after["counts"]["graphics"] == len(kept) + 4


@pytest.mark.parametrize("kwargs,message", [
    ({"outline_points": SQUARE, "corner_radius": 16}, "too large for the 30 mm edge.*about 15 mm"),
    ({}, "either points or a circle"),
    ({"outline_points": SQUARE, "circle": [1, 1, 1]}, "either points or a circle"),
    ({"circle": [1, 1]}, "circle must be"),
    ({"circle": [1, 1, 5], "corner_radius": 1}, "no corners"),
    ({"outline_points": SQUARE, "cutouts": [{"circle": [39, 15, 4]}]}, "Cutout 0.*not entirely"),
    # Its first point is inside, the rest is not
    ({"outline_points": SQUARE, "cutouts": [{"circle": [1, 15, 4]}]}, "Cutout 0.*not entirely"),
    ({"outline_points": SQUARE, "cutouts": [{"circle": [60, 15, 4]}]}, "Cutout 0.*not entirely"),
    ({"outline_points": SQUARE, "cutouts": [{"circle": [20, 15, 4]}, {"circle": [20, 15, 1]}]},
     "Cutout 1.*overlaps"),
    ({"outline_points": SQUARE, "cutouts": [{"radius": 4}]}, "unknown keys"),
])
def test_bad_outlines_are_rejected(tmp_path, kwargs, message):
    path = tmp_path / "o.kicad_pcb"
    with pytest.raises(ValueError, match=message):
        server.pcb_set_board_outline(str(path), **kwargs)
    assert not path.exists()


def test_cutouts_need_an_outline(empty):
    with pytest.raises(ValueError, match="no outline yet"):
        server.pcb_add_board_cutouts(empty, [{"circle": [1, 1, 1]}])


# ── Mounting holes ──────────────────────────────────────────────────────────


@needs_pcbnew
@pytest.mark.parametrize("drill", [3.2, 2.0, 5.55])  # with M size, without, and not in the library
def test_unplated_mounting_hole(empty, drill):
    server.pcb_add_mounting_hole(empty, 10, 10, drill, plated=False)
    assert kicad(empty, "[(p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH, p.GetDrillSize().x, "
                        "p.GetNumber()) for p in board.GetPads()]") == [(True, drill * 1e6, "")]
    assert server.pcb_list_footprints(empty)["footprints"][0]["ref"] == "H1"


def test_unplated_hole_takes_no_pad_size(empty):
    with pytest.raises(ValueError, match="no pad"):
        server.pcb_add_mounting_hole(empty, 10, 10, 3.2, 6, plated=False)


# ── Texts and shapes ────────────────────────────────────────────────────────


@needs_pcbnew
@needs_kicad_cli
def test_texts_reach_kicad(empty):
    texts = [
        server.pcb_add_text(empty, 'Rev "B"\nline 2', 10, 10),
        server.pcb_add_text(empty, "back", 10, 20, "B.Silkscreen", 1.5, rotation=270,
                            horizontal="left", vertical="bottom"),
        server.pcb_add_text(empty, "copper", 20, 20, "B.Cu", bold=True, italic=True, mirror=False,
                            knockout=True),
    ]
    seen = kicad(empty, """{t.m_Uuid.AsString(): (t.GetText(), t.GetLayerName(), t.GetTextSize().x,
        t.GetTextThickness(), t.GetTextAngleDegrees() % 360, t.IsMirrored(), t.GetHorizJustify(),
        t.GetVertJustify(), t.IsBold(), t.IsItalic(), t.IsKnockout()) for t in board.GetDrawings()}""")
    assert [seen[t["uuid"]] for t in texts] == [
        ('Rev "B"\nline 2', "F.Silkscreen", 1e6, 150000, 0, False, 0, 0, False, False, False),
        ("back", "B.Silkscreen", 1.5e6, 225000, 270, True, -1, 1, False, False, False),
        ("copper", "B.Cu", 1e6, 200000, 0, False, 0, 0, True, True, True),
    ]
    found_by_drc(empty)
    assert server.pcb_delete_graphics(empty, [t["uuid"] for t in texts])["deleted_count"] == 3


@needs_pcbnew
def test_shapes_reach_kicad(empty):
    line = server.pcb_add_graphic(empty, "line", "F.SilkS", start=[1, 1], end=[5, 2])
    rect = server.pcb_add_graphic(empty, "rect", "F.Fab", start=[1, 1], end=[5, 4], filled=True)
    circle = server.pcb_add_graphic(empty, "circle", "B.SilkS", center=[10, 10], radius=2.5)
    arc = server.pcb_add_graphic(empty, "arc", "User.Drawings", start=[0, 0], mid=[1, 1],
                                 end=[2, 0], width=0.3)
    polygon = server.pcb_add_graphic(empty, "polygon", "F.SilkS", points=[[0, 0], [4, 0], [4, 3]],
                                     filled=True, width=0)
    seen = kicad(empty, """{s.m_Uuid.AsString(): (s.ShowShape(), s.GetLayerName(), s.GetWidth(),
        (s.IsSolidFill if hasattr(s, 'IsSolidFill') else s.IsFilled)(), round(s.GetLength()) if s.ShowShape() in ('Line', 'Arc') else 0)
        for s in board.GetDrawings()}""")
    assert seen == {
        line["uuid"]: ("Line", "F.Silkscreen", 150000, False, round(math.hypot(4, 1) * 1e6)),
        rect["uuid"]: ("Rect", "F.Fab", 150000, True, 0),
        circle["uuid"]: ("Circle", "B.Silkscreen", 150000, False, 0),
        arc["uuid"]: ("Arc", "User.Drawings", 300000, False, pytest.approx(math.pi * 1e6, abs=5)),
        polygon["uuid"]: ("Polygon", "F.Silkscreen", 0, True, 0),
    }


@pytest.mark.parametrize("call,message", [
    (lambda p: server.pcb_add_graphic(p, "line", "F.Cu", start=[0, 0], end=[1, 1]), "is copper"),
    (lambda p: server.pcb_add_graphic(p, "circle", "F.Fab", start=[0, 0], end=[1, 1]), "takes exactly"),
    (lambda p: server.pcb_add_graphic(p, "arc", "F.Fab", start=[0, 0], mid=[1, 1], end=[2, 2]), "in line"),
    (lambda p: server.pcb_add_graphic(p, "star", "F.Fab"), "shape must be"),
    (lambda p: server.pcb_add_text(p, " ", 1, 1), "empty"),
    (lambda p: server.pcb_add_text(p, "x", 1, 1, "Edge.Cuts"), "cut out"),
    (lambda p: server.pcb_add_text(p, "x", 1, 1, "User.9"), "not enabled"),
    (lambda p: server.pcb_add_text(p, "x", 1, 1, thickness=0.5), "quarter"),
    (lambda p: server.pcb_add_text(p, "x", 1, 1, horizontal="middle"), "horizontal"),
])
def test_bad_drawings_are_rejected(empty, call, message):
    before = Path(empty).read_text()
    with pytest.raises(ValueError, match=message):
        call(empty)
    assert Path(empty).read_text() == before


# ── Zones ───────────────────────────────────────────────────────────────────


@needs_pcbnew
@needs_kicad_cli
def test_update_zone(board):
    result = server.pcb_update_zone(
        board, uid(31), name='new "pour"', layers=["In2.Cu", "F.Cu"], priority=7, clearance=0.45,
        min_thickness=0.3, pad_connection="thru_hole_only", thermal_gap=0.35,
        thermal_bridge_width=0.55, locked=False, outline_points=[[2, 2], [30, 2], [30, 30]])
    assert result == {"updated": True, "needs_refill": True}
    assert kicad(board, f"""[(z.GetZoneName(), z.GetAssignedPriority(), z.GetLocalClearance(),
        z.GetMinThickness(), z.GetPadConnection() == pcbnew.ZONE_CONNECTION_THT_THERMAL,
        z.GetThermalReliefGap(), z.GetThermalReliefSpokeWidth(), z.IsLocked(),
        z.Outline().Area() / 1e12, [board.GetLayerName(i) for i in z.GetLayerSet().CuStack()])
        for z in board.Zones() if z.m_Uuid.AsString() == {uid(31)!r}]""") == [
        ('new "pour"', 7, 450000, 300000, True, 350000, 550000, False, 392.0, ["F.Cu", "In2.Cu"])]
    found_by_drc(board)


@needs_pcbnew
def test_update_zone_changes_only_what_is_given(board):
    before = pcb.read_pcb(board).zones
    assert server.pcb_update_zone(board, uid(31), name="", priority=0) == {
        "updated": True, "needs_refill": True}
    after = pcb.read_pcb(board).zones
    assert (after[0].name, after[0].priority) == ("", 0)
    before[0].name, before[0].priority = "", 0
    assert after == before
    assert server.pcb_update_zone(board, uid(31), locked=False)["needs_refill"] is False
    assert server.pcb_update_zone(board, uid(999), name="x") == {"updated": False}


def test_zone_clearance_and_pad_connection_change_separately(empty):
    zone = server.pcb_add_zone(empty, "GND", "F.Cu", SQUARE, pad_connection="solid")["uuid"]

    def connect_pads():
        return parse_file(empty).find("zone").find("connect_pads")

    server.pcb_update_zone(empty, zone, clearance=0.6)
    assert connect_pads().children[1] == "yes" and connect_pads().find("clearance").children[1] == 0.6
    server.pcb_update_zone(empty, zone, pad_connection="none")
    assert connect_pads().children[1] == "no" and connect_pads().find("clearance").children[1] == 0.6


@needs_pcbnew
def test_leaving_a_layer_drops_its_copper(empty):
    server.pcb_set_board_outline(empty, SQUARE)
    zone = server.pcb_add_zone(empty, "GND", ["F.Cu", "B.Cu"], SQUARE)["uuid"]
    server.pcb_add_via(empty, "GND", 20, 15)
    cli.fill_zones(empty)
    server.pcb_update_zone(empty, zone, layers="B.Cu")
    node, = parse_file(empty).find_all("zone")
    assert [str(p.find("layer").children[1]) for p in node.find_all("filled_polygon")] == ["B.Cu"]


@needs_pcbnew
def test_filled_zones_leave_out_rule_areas(empty):
    server.pcb_set_board_outline(empty, SQUARE)
    server.pcb_add_zone(empty, "GND", "F.Cu", SQUARE)
    server.pcb_add_keepout(empty, "*.Cu", SQUARE)
    assert server.pcb_fill_zones(empty) == {"filled_zones": 1}


@needs_pcbnew
@needs_kicad_cli
def test_keepout(empty):
    every = server.pcb_add_keepout(empty, "*.Cu", SQUARE, name="antenna")["uuid"]
    one = server.pcb_add_keepout(empty, "F.Cu", SQUARE, ["footprints", "pads"])["uuid"]
    server.pcb_update_zone(empty, one, not_allowed=["tracks"])
    assert kicad(empty, """{z.m_Uuid.AsString(): (z.GetIsRuleArea(), z.GetZoneName(),
        len(list(z.GetLayerSet().CuStack())), z.GetDoNotAllowTracks(), z.GetDoNotAllowVias(),
        z.GetDoNotAllowPads(), (z.GetDoNotAllowZoneFills if hasattr(z, 'GetDoNotAllowZoneFills') else z.GetDoNotAllowCopperPour)(), z.GetDoNotAllowFootprints())
        for z in board.Zones()}""") == {
        every: (True, "antenna", 4, True, True, False, True, False),
        one: (True, "", 1, True, False, False, False, False)}
    found_by_drc(empty)


@pytest.mark.parametrize("call,message", [
    (lambda p: server.pcb_update_zone(p, uid(31)), "at least one setting"),
    (lambda p: server.pcb_update_zone(p, uid(31), not_allowed=["vias"]), "is a copper zone"),
    (lambda p: server.pcb_update_zone(p, uid(32), clearance=1), "rule area, which has no clearance"),
    (lambda p: server.pcb_update_zone(p, uid(31), pad_connection="glue"), "pad_connection"),
    (lambda p: server.pcb_update_zone(p, uid(31), layers="F.SilkS"), "copper layer"),
    (lambda p: server.pcb_add_keepout(p, "F.Cu", SQUARE, []), "at least one of tracks"),
    (lambda p: server.pcb_add_keepout(p, "F.Cu", SQUARE, ["copper"]), "at least one of tracks"),
])
def test_bad_zone_edits_are_rejected(board, call, message):
    before = Path(board).read_text()
    with pytest.raises(ValueError, match=message):
        call(board)
    assert Path(board).read_text() == before


def test_delete_zones(board):
    assert server.pcb_delete_zones(board, [uid(32), uid(11)]) == {
        "results": [True, False], "deleted_count": 1}
    assert [z.uuid for z in pcb.read_pcb(board).zones] == [uid(31)]


# ── Batches and flags ───────────────────────────────────────────────────────


@needs_pcbnew
def test_batches(empty):
    traces = server.pcb_add_traces(empty, [
        {"net_name": "SIG", "layer": "F.Cu", "width": 0.2, "points": [[1, 1], [5, 1], [5, 5]]},
        {"net_name": "NEW", "layer": "In1.Cu", "width": 0.3, "points": [[1, 9], [5, 9]]}])["uuids"]
    vias = server.pcb_add_vias(empty, [
        {"net_name": "SIG", "x": 5, "y": 5},
        {"net_name": "NEW", "x": 1, "y": 9, "size": 0.5, "drill": 0.2, "via_type": "blind",
         "layers": ["F.Cu", "In1.Cu"]}])["uuids"]
    assert [len(t) for t in traces] == [2, 1]
    dump = pcbnew_dump(empty)
    assert dump["traces"][traces[0][1]][:5] == [[5, 1], [5, 5], 0.2, "F.Cu", "SIG"]
    assert dump["traces"][traces[1][0]][2:5] == [0.3, "In1.Cu", "NEW"]
    assert dump["vias"][vias[0]][1:6] == [0.8, 0.4, "through", ["F.Cu", "B.Cu"], "SIG"]
    assert dump["vias"][vias[1]][1:6] == [0.5, 0.2, "blind/buried", ["F.Cu", "In1.Cu"], "NEW"]


def test_move_footprints(board):
    assert server.pcb_move_footprints(board, [
        {"reference": "R1", "x": 70}, {"reference": uid(200), "rotation": 90}]) == {"moved": 2}
    parts = {f.reference: f for f in pcb.read_pcb(board).footprints}
    assert (parts["R1"].position.x, parts["R1"].position.y, parts["R1"].rotation) == (70, 20, 30)
    assert (parts["R2"].position.x, parts["R2"].rotation) == (40, 90)
    assert parts["R2"].pads[0].rotation == 90


@pytest.mark.parametrize("call,message", [
    (lambda p: server.pcb_move_footprints(p, [{"reference": "R1", "x": 1}, {"reference": "R9", "x": 1}]),
     "Move 1: No footprint 'R9'"),
    (lambda p: server.pcb_move_footprints(p, [{"reference": "R1", "x": 1}, {"reference": uid(100), "y": 1}]),
     "Move 1: .*twice"),
    (lambda p: server.pcb_move_footprints(p, [{"reference": "R1", "X": 1}]), r"unknown keys \['X'\]"),
    (lambda p: server.pcb_move_footprints(p, [{"reference": "R1"}]), "Give x, y or rotation"),
    (lambda p: server.pcb_move_footprints(p, []), "at least one move"),
    (lambda p: server.pcb_add_vias(p, [{"net_name": "SIG", "x": 1, "y": 1}, {"net_name": "SIG", "x": 1}]),
     "Via 1: It needs 'y'"),
    (lambda p: server.pcb_add_traces(p, [
        {"net_name": "SIG", "layer": "F.Cu", "width": 1, "points": [[0, 0], [1, 1]]},
        {"net_name": "SIG", "layer": "F.Mask", "width": 1, "points": [[0, 0], [1, 1]]}]),
     "Trace 1: 'F.Mask' is not"),
    (lambda p: server.pcb_set_footprint_flags(p, ["R1", "R9"], dnp=False), "No footprint 'R9'"),
    (lambda p: server.pcb_set_footprint_flags(p, ["R1"]), "at least one flag"),
])
def test_a_bad_entry_stops_the_whole_batch(board, call, message):
    before = Path(board).read_text()
    with pytest.raises(ValueError, match=message):
        call(board)
    assert Path(board).read_text() == before


@needs_pcbnew
def test_footprint_flags(board):
    def flags():
        return {f[1]: [f[6], f[7], f[9], f[10]] for f in pcbnew_dump(board)["footprints"]}

    assert flags() == {"R1": [True] * 4, "R2": [False] * 4, "J1": [False] * 4}
    original = Path(board).read_text()
    assert server.pcb_set_footprint_flags(board, ["R2", "J1"], locked=True, dnp=True,
                                          exclude_from_bom=True) == {"updated": 2}
    assert flags() == {"R1": [True] * 4, "R2": [True, True, True, False],
                       "J1": [True, True, True, False]}
    server.pcb_set_footprint_flags(board, ["R1"], locked=False, exclude_from_position_files=False)
    assert flags()["R1"] == [False, True, True, False]
    assert original.count("(attr") == Path(board).read_text().count("(attr")


@needs_pcbnew
def test_flags_on_a_footprint_without_attributes(tmp_path):
    part = footprint("R1", 100, 5, 5).replace("(attr smd)", "").replace(
        '(footprint "Test:R_0603" ', '(footprint "Test:R_0603" locked ')
    path = fixtures.write(tmp_path / "f.kicad_pcb", fixtures.HEADER + part + ")")
    server.pcb_set_footprint_flags(path, ["R1"], locked=False, dnp=True)
    assert pcbnew_dump(path)["footprints"][0][6:8] == [False, True]
    server.pcb_set_footprint_flags(path, ["R1"], dnp=False)
    assert "(attr" not in Path(path).read_text()


# ── Questions answered by KiCad ─────────────────────────────────────────────


@needs_pcbnew
def test_footprint_details(board):
    part = server.pcb_get_footprint(board, "R1")
    assert part["reference"] == "R1" and part["pads"][0]["net_name"] == "GND"
    courtyard, = part["courtyards"]
    turn = math.radians(30)
    # A 2.95 x 1.45 rectangle turned by 30 degrees around (20, 20)
    half_width = 1.475 * math.cos(turn) + 0.725 * math.sin(turn)
    assert courtyard["side"] == "front"
    assert courtyard["bounding_box"][0] == pytest.approx(20 - half_width, abs=0.01)
    assert courtyard["area"] == pytest.approx(2.95 * 1.45, rel=1e-3)
    assert part["bounding_box"][0] <= courtyard["bounding_box"][0] + 0.01
    assert server.pcb_get_footprint(board, uid(200))["reference"] == "R2"
    with pytest.raises(ValueError, match="No footprint 'R9'"):
        server.pcb_get_footprint(board, "R9")


@needs_pcbnew
def test_net_details_and_connections(tmp_path):
    parts = [footprint(f"R{i}", 100 * i, 10 * i, 10) for i in (1, 2, 3)]
    path = fixtures.write(tmp_path / "n.kicad_pcb", fixtures.HEADER + "\n".join(parts) + ")")
    server.pcb_set_board_outline(path, SQUARE)
    server.pcb_add_traces(path, [
        {"net_name": "SIG", "layer": "F.Cu", "width": 0.2,
         "points": [[10.825, 10], [10.825, 13], [20.825, 13], [20.825, 10]]},
        {"net_name": "SIG", "layer": "B.Cu", "width": 0.4, "points": [[1, 25], [5, 25]]}])
    net = server.pcb_get_net(path, "SIG")
    assert net["pad_groups"] == [["R1.2", "R2.2"], ["R3.2"]]
    assert (net["connected"], net["loose_tracks"], net["traces"]) == (False, 1, 4)
    assert net["length"] == 20 and net["length_by_layer"] == {"F.Cu": 16, "B.Cu": 4}
    assert net["length_by_width"] == {"0.2": 16, "0.4": 4}

    # A pour joins ground, but only once it is filled
    zone = server.pcb_add_zone(path, "GND", "F.Cu", SQUARE)["uuid"]
    unfilled = server.pcb_get_net(path, "GND")
    assert len(unfilled["pad_groups"]) == 3 and "not filled" in unfilled["note"]
    cli.fill_zones(path)
    filled = server.pcb_get_net(path, "GND")
    assert filled["connected"] and "note" not in filled and filled["zones"][0]["uuid"] == zone
    # A keepout that splits the pour splits the net
    server.pcb_add_keepout(path, "F.Cu", [[14, -1], [15, -1], [15, 31], [14, 31]])
    cli.fill_zones(path)
    assert server.pcb_get_net(path, "GND")["pad_groups"] == [["R2.1", "R3.1"], ["R1.1"]]

    with pytest.raises(ValueError, match="no net 'GMD'.*GND"):
        server.pcb_get_net(path, "GMD")


@needs_pcbnew
@pytest.mark.skipif(not STICKHUB.exists(), reason="KiCad demos not installed")
def test_connections_agree_with_kicad_on_a_partly_routed_board(tmp_path):
    root = parse_file(str(STICKHUB))
    text = STICKHUB.read_text()
    doomed = [t.find("uuid").children[1] for t in root.children[1:]
              if getattr(t, "tag", None) in ("segment", "arc", "via")][::7]
    path = fixtures.write(tmp_path / "s.kicad_pcb", text)
    pcb.delete_elements_batch(path, [str(u) for u in doomed])
    script = Path(server.__file__).with_name("pcbnew_script.py")
    ours, theirs = eval(cli._run_pcbnew(f"""
import pcbnew, runpy
script = runpy.run_path({str(script)!r})
board = pcbnew.LoadBoard({path!r})
found = [script["connected_groups"](board, n) for n in range(1, board.GetNetCount())]
board.GetConnectivity().RecalculateRatsnest()
print("OUT", (sum(max(0, len(pads) + loose - 1) for pads, loose in found),
              board.GetConnectivity().GetUnconnectedCount(False)))""").rpartition("OUT")[2])
    assert ours == theirs > 50
    assert server.pcb_get_statistics(path)["unrouted_connections"] == theirs


@needs_pcbnew
def test_statistics(board):
    stats = server.pcb_get_statistics(board)
    dump = pcbnew_dump(board)
    assert (stats["board"]["width"], stats["board"]["height"]) == pytest.approx((100, 60), abs=0.01)
    assert stats["board"]["area"] == pytest.approx(dump["outline_area"], abs=0.01)
    assert stats["board"]["cutouts"] == 2 and stats["thickness"] == 1.2
    assert stats["copper_layers"] == 4 and stats["nets"] == 3
    assert stats["footprints"] == {
        "total": 3, "front": 3, "smd": 2, "through_hole": 1, "dnp": 1, "locked": 1}
    assert stats["vias"] == {"total": 4, "through": 1, "blind_or_buried": 2, "micro": 1}
    assert stats["pads"] == {"total": 6, "smd": 4, "through_hole": 2}
    assert (stats["min_drill"], stats["traces"]["min_width"]) == (0.1, 0.3)
    assert stats["zones"] == {"total": 1, "unfilled": 1} and stats["rule_areas"] == 1


@needs_pcbnew
@needs_kicad_cli
def test_placement_agrees_with_drc(tmp_path):
    turned = footprint("R5", 500, 30, 11.5, 90)
    parts = [
        footprint("R1", 100, 10, 10), footprint("R2", 200, 12.5, 10),  # overlap by 0.46 mm
        footprint("R3", 300, 20, 10), footprint("R4", 400, 22.96, 10),  # touch
        footprint("R6", 600, 30, 10), turned,
        footprint("R7", 700, 39, 20), footprint("R8", 800, 60, 20),  # over the edge, and outside
        footprint("R9", 900, 20, 20).replace("F.CrtYd", "F.Fab"),
    ]
    path = fixtures.write(tmp_path / "p.kicad_pcb", fixtures.HEADER + "\n".join(parts) + ")")
    server.pcb_set_board_outline(path, SQUARE)
    pcb.flip_footprint(path, "R4")
    pcb.move_footprint(path, "R4", 20, 10)  # under R3, on the other side
    result = server.pcb_check_placement(path)
    pairs = {frozenset((o["a"]["ref"], o["b"]["ref"])) for o in result["overlaps"]}
    assert pairs == {frozenset(("R1", "R2")), frozenset(("R5", "R6"))}
    assert found_by_drc(path)["courtyards_overlap"] == len(pairs)
    first = next(o for o in result["overlaps"] if o["a"]["ref"] == "R1")
    assert first["area"] == pytest.approx(0.46 * 1.46, abs=0.02)
    assert {o["ref"]: o["outside_percent"] for o in result["outside"]} == {
        "R7": pytest.approx(16.2, abs=0.5), "R8": 100}
    assert [m["ref"] for m in result["missing_courtyard"]] == ["R9"]
    assert result["ok"] is False and result["outline"] == "ok"


@needs_pcbnew
def test_placement_without_an_outline(tmp_path):
    path = fixtures.write(tmp_path / "p.kicad_pcb",
                          fixtures.HEADER + footprint("R1", 100, 5, 5) + ")")
    result = server.pcb_check_placement(path)
    assert result["ok"] is False and "missing" in result["outline"]


@needs_pcbnew
def test_part_in_its_own_opening_is_not_outside(board):
    assert server.pcb_check_placement(board)["outside"] == []


# ── Stitching ───────────────────────────────────────────────────────────────


@pytest.fixture
def poured(tmp_path):
    """Ground on both outer layers, with a pad, a track, a hole and a keepout in the way."""
    path = fixtures.write(tmp_path / "s.kicad_pcb",
                          fixtures.HEADER + footprint("R1", 100, 10, 10) + ")")
    server.pcb_set_board_outline(path, SQUARE, cutouts=[{"circle": [30, 20, 2]}])
    zone = server.pcb_add_zone(path, "GND", "F.Cu", SQUARE)["uuid"]
    server.pcb_add_zone(path, "GND", "B.Cu", SQUARE)
    server.pcb_add_trace(path, "SIG", "In1.Cu", 0.3, [[0.6, 20], [27, 20]])
    server.pcb_add_mounting_hole(path, 5, 25, 3.2, plated=False)
    server.pcb_add_keepout(path, "In2.Cu", [[33, 3], [38, 3], [38, 8], [33, 8]], ["vias"])
    return path, zone


@needs_pcbnew
@needs_kicad_cli
def test_stitching_vias_pass_drc(poured):
    path, zone = poured
    cli.fill_zones(path)
    before = found_by_drc(path)
    planned = server.pcb_add_stitching_vias(path, zone, 2.5, dry_run=True)
    assert len(pcb.read_pcb(path).vias) == 0
    result = server.pcb_add_stitching_vias(path, zone, 2.5)
    assert result["positions"] == planned["positions"] and result["vias"] > 100
    vias = pcb.read_pcb(path).vias
    assert [[v.position.x, v.position.y] for v in vias] == result["positions"]
    assert {(v.net_name, v.type) for v in vias} == {("GND", "through")}
    # Obstacles that the zone's own copper doesn't already go around
    assert {"too close: rule area", "too close: copper of another net"} <= set(result["skipped"])
    cli.fill_zones(path)
    assert found_by_drc(path) - before == Counter()

    with pytest.raises(ValueError, match="No via fits.*near a via"):
        server.pcb_add_stitching_vias(path, zone, 2.5)


@needs_pcbnew
@needs_kicad_cli
def test_stitching_vias_follow_custom_rules(poured):
    path, zone = poured
    server.project_set_custom_rules(path, """(rule "away from SIG"
        (condition "A.Type == 'Via' && B.NetName == 'SIG'") (constraint clearance (min 3mm)))""")
    cli.fill_zones(path)
    before = found_by_drc(path)
    unruled = server.pcb_add_stitching_vias(path, zone, 5, dry_run=True)
    result = server.pcb_add_stitching_vias(path, zone, 2.5)
    # SIG runs along y = 20, so the rows at 17.5 and 22.5 are too close, 15 and 25 are not
    rows = {y for x, y in result["positions"] if x < 27}
    assert {15, 25} <= rows and not {17.5, 20, 22.5} & rows
    assert result["skipped"]["rejected by DRC, with the custom rules"] > 10
    assert unruled["vias"] > 10
    cli.fill_zones(path)
    assert found_by_drc(path) - before == Counter()


@needs_pcbnew
@needs_kicad_cli
def test_stitching_keeps_one_of_two_vias_that_only_conflict_with_each_other(poured):
    path, zone = poured
    server.project_set_custom_rules(path, """(rule "sparse"
        (condition "A.Type == 'Via' && B.Type == 'Via'") (constraint hole_to_hole (min 3mm)))""")
    cli.fill_zones(path)
    before = found_by_drc(path)
    result = server.pcb_add_stitching_vias(path, zone, 2.5)
    assert result["vias"] > 20
    assert min(math.dist(a, b) for a in result["positions"] for b in result["positions"]
               if a != b) > 3
    cli.fill_zones(path)
    assert found_by_drc(path) - before == Counter()


@needs_pcbnew
def test_stitching_needs_filled_copper_on_two_layers(poured):
    path, zone = poured
    with pytest.raises(ValueError, match="not filled"):
        server.pcb_add_stitching_vias(path, zone)
    other = next(z.uuid for z in pcb.read_pcb(path).zones if z.layers == ["B.Cu"])
    server.pcb_delete_zones(path, [other])
    cli.fill_zones(path)
    with pytest.raises(ValueError, match="second layer"):
        server.pcb_add_stitching_vias(path, zone)


@needs_pcbnew
def test_stitching_limits(poured):
    path, zone = poured
    cli.fill_zones(path)
    before = Path(path).read_text()
    for kwargs, message in (({"spacing": 1}, "more than max_vias"), ({"spacing": 0.5}, "at least size"),
                            ({"size": 0.4, "drill": 0.1}, "design rules")):
        with pytest.raises(ValueError, match=message):
            server.pcb_add_stitching_vias(path, zone, **kwargs)
    assert Path(path).read_text() == before
    wide = server.pcb_add_stitching_vias(path, zone, 2.5, clearance=2.2, dry_run=True)
    assert wide["vias"] < server.pcb_add_stitching_vias(path, zone, 2.5, dry_run=True)["vias"]
    # From the middle of the 0.3 mm track to the middle of a 0.6 mm via
    near = [math.hypot(x - min(max(x, 0.6), 27), y - 20) for x, y in wide["positions"]]
    assert min(near) >= 0.15 + 2.2 + 0.3
