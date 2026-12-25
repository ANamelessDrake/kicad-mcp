"""pcb_read, its filters and the listings, compared with what KiCad sees."""

from pathlib import Path

import pytest

from kicad_mcp import board_read, geometry, pcb, server
from kicad_mcp.sexp_parser import parse
from tests import board_fixtures as fixtures
from tests.board_fixtures import uid
from tests.conftest import needs_pcbnew
from tests.pcbnew_dump import pcbnew_dump

STICKHUB = Path("/usr/share/kicad/demos/stickhub/StickHub.kicad_pcb")


@pytest.fixture
def board(tmp_path):
    return fixtures.write(tmp_path / "b.kicad_pcb")


def by_uuid(found):
    return {item.uuid: item for item in found}


def xy(point):
    return [point.x, point.y]


def area(points):
    return geometry.polygon_area([(p.x, p.y) for p in points])


# ── Against KiCad ───────────────────────────────────────────────────────────


@needs_pcbnew
@pytest.mark.parametrize("source", ["fixture", pytest.param("stickhub", marks=pytest.mark.skipif(
    not STICKHUB.exists(), reason="KiCad demos not installed"))])
def test_reads_what_kicad_reads(board, source):
    path = board if source == "fixture" else str(STICKHUB)
    kicad, data = pcbnew_dump(path), pcb.read_pcb(path)

    ours = {t.uuid: [xy(t.start), xy(t.end), t.width, t.layer, t.net_name, t.mid is not None,
                     t.locked] for t in data.traces}
    assert ours == kicad["traces"]
    assert any(t.mid for t in data.traces)

    kinds = {"blind": "blind/buried", "buried": "blind/buried"}
    ours = {v.uuid: [xy(v.position), v.size, v.drill, kinds.get(v.type, v.type), v.layers,
                     v.net_name, v.locked] for v in data.vias}
    assert ours == kicad["vias"]

    for zone in data.zones:
        *expected, zone_area, locked = kicad["zones"].pop(zone.uuid)
        assert [sorted(zone.layers), zone.name, zone.priority, zone.not_allowed is not None,
                zone.net_name, zone.clearance or 0] == expected
        assert zone.locked == locked
        assert area(zone.outline) - sum(map(area, zone.holes)) == pytest.approx(zone_area, rel=0.01)
    assert not kicad["zones"]

    ours = sorted(
        [f.uuid, f.reference, f.value, xy(f.position), round(f.rotation, 3), f.layer, f.locked,
         f.dnp, "exclude_from_bom" in f.attributes, "exclude_from_pos_files" in f.attributes]
        for f in data.footprints)
    assert ours == sorted(f[:8] + f[9:] for f in kicad["footprints"])

    pads = {p[0]: p[1:] for p in kicad["pads"]}
    assert len(pads) == sum(len(f.pads) for f in data.footprints)
    ours = sorted((p.number, p.net_name, round(p.absolute_position.x, 4),
                   round(p.absolute_position.y, 4), p.size, round(p.rotation % 360, 3),
                   sorted(set(p.drill or []))) for f in data.footprints for p in f.pads)
    assert ours == sorted((number, net, round(at[0], 4), round(at[1], 4), size, rotation, drill)
                          for number, at, size, drill, net, _, rotation in pads.values())

    assert kicad["outline_ok"]
    assert (1 + len(data.other_outlines), len(data.board_cutouts)) == (
        kicad["outlines"], kicad["cutouts"])
    assert area(data.board_outline) - sum(map(area, data.board_cutouts)) == pytest.approx(
        kicad["outline_area"], rel=2e-3)
    assert data.thickness == kicad["thickness"]


# ── Details KiCad's Python module doesn't offer ─────────────────────────────


def test_blind_and_buried_vias_are_told_apart(board):
    vias = by_uuid(pcb.read_pcb(board).vias)
    assert [vias[uid(n)].type for n in (21, 22, 23, 24)] == ["through", "blind", "buried", "micro"]


def test_zone_settings(board):
    pour, keepout = pcb.read_pcb(board).zones
    assert pour.layers == ["F.Cu", "B.Cu"] and pour.layer == "F.Cu"
    assert (pour.pad_connection, pour.thermal_gap, pour.thermal_bridge_width,
            pour.min_thickness) == ("solid", 0.4, 0.6, 0.2)
    assert keepout.not_allowed == ["tracks", "vias", "copperpour"]
    assert keepout.layers == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def test_texts_and_graphics(board):
    data = pcb.read_pcb(board)
    text, = data.texts
    assert (text.text, text.layer, text.rotation, text.size, text.justify, text.locked) == (
        'Rev "A"', "B.SilkS", 90, [1.5, 1.2], ["left", "mirror"], True)
    shapes = {g.uuid: g for g in data.graphics}
    assert shapes[uid(6)].shape == "circle" and shapes[uid(6)].radius == 5
    assert shapes[uid(2)].shape == "arc" and xy(shapes[uid(2)].mid) == [97.071068, 2.928932]
    assert shapes[uid(8)].filled and len(shapes[uid(8)].points) == 3
    assert not shapes[uid(6)].filled


def test_layer_table(board):
    layers = {entry.name: entry for entry in pcb.read_pcb(board).layers}
    assert (layers["In1.Cu"].type, layers["In1.Cu"].user_name) == ("power", "ground")


def test_open_outline_is_chained_from_either_end(tmp_path):
    lines = [((10, 0), (20, 0)), ((0, 0), (10, 0)), ((20, 0), (20, 9))]
    body = "".join(f'(gr_line (start {a} {b}) (end {c} {d}) (layer "Edge.Cuts"))'
                   for (a, b), (c, d) in lines)
    path = fixtures.write(tmp_path / "open.kicad_pcb", fixtures.HEADER + body + ")")
    data = pcb.read_pcb(path)
    assert sorted(map(xy, data.board_outline)) == [[0, 0], [10, 0], [20, 0], [20, 9]]
    assert not data.other_outlines


def test_second_board_in_a_panel_is_not_a_cutout(tmp_path):
    body = "".join(f'(gr_rect (start {x} 0) (end {x + size} {size}) (layer "Edge.Cuts"))'
                   for x, size in ((0, 20), (30, 10), (5, 5)))
    data = pcb.read_pcb(fixtures.write(tmp_path / "p.kicad_pcb", fixtures.HEADER + body + ")"))
    assert (len(data.board_cutouts), len(data.other_outlines)) == (1, 1)
    assert min(p.x for p in data.other_outlines[0]) == 30


def test_items_of_kicad_7_have_uuids(tmp_path):
    text = (fixtures.EVERYTHING.replace("(uuid ", "(tstamp ")
            .replace("(locked yes)", "locked"))
    data = pcb.read_pcb(fixtures.write(tmp_path / "old.kicad_pcb", text))
    assert uid(12) in by_uuid(data.traces)
    assert by_uuid(data.footprints)[uid(100)].locked
    assert not by_uuid(data.footprints)[uid(200)].locked


def test_full_circle_arc_extent():
    node = parse("(gr_arc (start 5 0) (mid -5 0) (end 5 0))")
    xs, ys = zip(*geometry.extent_points(node))
    assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx((-5, -5, 5, 5))


# ── Filters ─────────────────────────────────────────────────────────────────


def uuids(result, section):
    return {item["uuid"] for item in result[section]}


def test_default_read_keeps_the_old_sections_and_counts_the_rest(board):
    result = server.pcb_read(board)
    assert {"nets", "footprints", "traces", "vias", "zones", "board_outline"} <= set(result)
    assert "texts" not in result and result["counts"]["texts"] == 1
    r2 = next(f for f in result["footprints"] if f["reference"] == "R2")
    assert r2["pads"][1]["net_name"] == "SIG"
    assert "locked" not in r2 and "dnp" not in r2


def test_sections(board):
    result = server.pcb_read(board, sections=["texts", "vias"])
    assert set(result) == {"thickness", "counts", "texts", "vias"}
    with pytest.raises(ValueError, match="Unknown sections"):
        server.pcb_read(board, sections=["tracks"])


def test_net_filter(board):
    result = server.pcb_read(board, net="VCC")
    assert [f["reference"] for f in result["footprints"]] == ["J1"]
    assert [n["name"] for n in result["nets"]] == ["VCC"]
    assert result["traces"] == result["vias"] == result["zones"] == []
    with pytest.raises(ValueError, match="no net 'VC'.*VCC"):
        server.pcb_read(board, net="VC")


def test_layer_filter(board):
    result = server.pcb_read(board, layer="In1.Cu")
    # the through via passes it, the blind and buried ones end there, the micro via doesn't reach
    assert uuids(result, "vias") == {uid(21), uid(22), uid(23)}
    assert uuids(result, "zones") == {uid(32)}
    assert result["traces"] == result["footprints"] == []
    assert uuids(server.pcb_read(board, layer="ground"), "vias") == {uid(21), uid(22), uid(23)}
    silk = server.pcb_read(board, layer="F.Silkscreen", sections=["graphics", "vias"])
    assert uuids(silk, "graphics") == {uid(8)} and silk["vias"] == []
    with pytest.raises(ValueError, match="not enabled"):
        server.pcb_read(board, layer="In9.Cu")


def test_region_filter(board):
    result = server.pcb_read(board, region=[24, 14, 9.5, 5], sections=[
        "traces", "vias", "footprints", "zones", "graphics"])
    assert uuids(result, "traces") == {uid(11), uid(12)}
    assert len(result["vias"]) == 4 and result["footprints"] == []
    assert uuids(result, "zones") == {uid(31)}
    assert result["graphics"] == []
    # J1's pad is inside although its origin isn't
    assert [f["ref"] for f in server.pcb_list_footprints(board, region=[58, 44, 64, 48])[
        "footprints"]] == ["J1"]
    with pytest.raises(ValueError, match="region"):
        server.pcb_read(board, region=[1, 2, 3])


def test_refs_filter(board):
    result = server.pcb_read(board, refs=["R2", "R9"])
    assert [f["reference"] for f in result["footprints"]] == ["R2"]
    assert result["refs_not_found"] == ["R9"]
    assert "traces" not in result


def test_large_polygons_are_summarized(tmp_path):
    points = " ".join(f"(xy {i % 20} {i // 20})" for i in range(200))
    body = f'(gr_poly (pts {points}) (fill solid) (layer "F.SilkS"))'
    path = fixtures.write(tmp_path / "logo.kicad_pcb", fixtures.HEADER + body + ")")
    shape, = server.pcb_read(path, sections=["graphics"])["graphics"]
    assert shape["point_count"] == 200 and shape["bounding_box"] == [0, 0, 19, 9]
    assert "points" not in shape


# ── Listings ────────────────────────────────────────────────────────────────


def test_list_footprints(board):
    result = server.pcb_list_footprints(board)
    assert [f["ref"] for f in result["footprints"]] == ["J1", "R1", "R2"]
    assert result["footprints"][1] == {
        "ref": "R1", "value": "10K", "lib": "Test:R_0603", "x": 20, "y": 20, "rotation": 30,
        "layer": "F.Cu", "pads": 2, "dnp": True, "locked": True}
    assert server.pcb_list_footprints(board, net="SIG")["count"] == 2


def test_list_footprints_sorts_naturally_and_marks_shared_references(tmp_path):
    parts = [fixtures.footprint(ref, n, n, 5) for ref, n in
             (("R10", 100), ("R2", 101), ("R2", 102), ("", 103), ("3V", 104))]
    path = fixtures.write(tmp_path / "f.kicad_pcb", fixtures.HEADER + "\n".join(parts) + ")")
    listed = board_read.list_footprints(path)
    assert [f["ref"] for f in listed] == ["", "3V", "R2", "R2", "R10"]
    assert [f.get("uuid") for f in listed] == [None, None, uid(101), uid(102), None]


def test_list_nets(board):
    result = server.pcb_list_nets(board)
    assert result["nets"] == [
        {"name": "GND", "pads": 2, "traces": 0, "vias": 0, "zones": 1},
        {"name": "SIG", "pads": 2, "traces": 2, "vias": 4, "zones": 0},
        {"name": "VCC", "pads": 1, "traces": 0, "vias": 0, "zones": 0},
    ]
    assert server.pcb_list_nets(board, "gn")["count"] == 1
