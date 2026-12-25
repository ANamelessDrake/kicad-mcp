"""Vias and zones on chosen layers, curved tracks, and items that share a UUID."""

import json
import re
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, server
from tests import board_fixtures as fixtures
from tests.board_fixtures import footprint, uid
from tests.conftest import needs_kicad_cli, needs_pcbnew
from tests.pcbnew_dump import pcbnew_dump

SQUARE = [(5, 5), (30, 5), (30, 30), (5, 30)]


@pytest.fixture
def board(tmp_path):
    return fixtures.write(tmp_path / "b.kicad_pcb")


@pytest.fixture
def shared(tmp_path):
    """Two copies of a footprint sharing all UUIDs but their own, and other repeats."""
    copy = footprint("R2", 100, 40, 20).replace(uid(100), uid(200))
    twin = f'(segment (start {{x}} 9) (end 30 9) (width 0.2) (layer "F.Cu") (net 2) (uuid "{uid(1)}"))'
    body = "\n".join([
        footprint("R1", 100, 20, 20), copy, twin.format(x=1), twin.format(x=2),
        f'(via (at 5 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2) (uuid "{uid(1001)}"))',
        f'''(dimension (type aligned) (layer "Dwgs.User") (uuid "{uid(5)}") (pts (xy 0 0) (xy 9 0))
          (height 3) (gr_text "9 mm" (at 4 2 0) (layer "Dwgs.User") (uuid "{uid(5)}")
          (effects (font (size 1 1) (thickness 0.15))))
          (format (prefix "") (suffix "") (units 3) (units_format 1) (precision 4))
          (style (thickness 0.1) (arrow_length 1.27) (text_position_mode 0) (extension_height 0.6)
            (extension_offset 0.5) keep_text_aligned))''',
        # The via shares a UUID with a pad, which can't be in a group on the board
        f'(group "clear" (uuid "{uid(50)}") (members "{uid(1001)}" "{uid(100)}"))',
        f'(group "vague" (uuid "{uid(51)}") (members "{uid(1)}" "{uid(200)}"))',
    ])
    return fixtures.write(tmp_path / "s.kicad_pcb", fixtures.HEADER + body + ")\n")


def unchanged(path, text):
    return Path(path).read_text() == text


# ── Vias ────────────────────────────────────────────────────────────────────


@needs_pcbnew
@needs_kicad_cli
def test_via_types_reach_kicad(tmp_path):
    path = fixtures.write(tmp_path / "v.kicad_pcb", fixtures.HEADER + ")")
    pcb.set_board_outline(path, [(0, 0), (50, 0), (50, 50), (0, 50)])
    wanted = {
        server.pcb_add_via(path, "SIG", 10, 10)["uuid"]: ["through", ["F.Cu", "B.Cu"]],
        server.pcb_add_via(path, "SIG", 12, 10, 0.6, 0.3, "blind", ["In1.Cu", "F.Cu"])["uuid"]:
            ["blind/buried", ["F.Cu", "In1.Cu"]],
        server.pcb_add_via(path, "SIG", 14, 10, 0.6, 0.3, "buried", ["In1.Cu", "In2.Cu"])["uuid"]:
            ["blind/buried", ["In1.Cu", "In2.Cu"]],
        server.pcb_add_via(path, "SIG", 16, 10, 0.3, 0.1, "micro", ["In2.Cu", "B.Cu"])["uuid"]:
            ["micro", ["In2.Cu", "B.Cu"]],
    }
    assert {u: v[3:5] for u, v in pcbnew_dump(path)["vias"].items()} == wanted
    cli.run_drc(path)  # raises if KiCad can't load the board


@pytest.mark.parametrize("via_type,layers,message", [
    ("blind", None, "needs layers"),
    ("blind", ["F.Cu", "B.Cu"], "one outer layer"),
    ("buried", ["F.Cu", "In1.Cu"], "two inner"),
    ("micro", ["F.Cu", "In2.Cu"], "neighbouring"),
    ("through", ["F.Cu", "In1.Cu"], "goes from F.Cu to B.Cu"),
    ("blind", ["F.Cu", "In7.Cu"], "not an enabled copper layer"),
    ("blind", ["F.Cu"], "two different"),
    ("tented", None, "via_type must be"),
])
def test_impossible_vias_are_rejected(board, via_type, layers, message):
    before = Path(board).read_text()
    with pytest.raises(ValueError, match=message):
        pcb.add_via(board, "SIG", 30, 30, via_type=via_type, layers=layers)
    assert unchanged(board, before)


# ── Zones ───────────────────────────────────────────────────────────────────


@needs_pcbnew
def test_zone_on_several_layers(board):
    several = server.pcb_add_zone(board, "GND", ["B.Cu", "In1.Cu"], SQUARE)["uuid"]
    every = server.pcb_add_zone(board, "GND", "*.Cu", SQUARE)["uuid"]
    one = server.pcb_add_zone(board, "GND", "In2.Cu", SQUARE)["uuid"]
    zones = pcbnew_dump(board)["zones"]
    assert zones[several][0] == ["B.Cu", "In1.Cu"]
    assert zones[every][0] == ["B.Cu", "F.Cu", "In1.Cu", "In2.Cu"]
    assert zones[one][0] == ["In2.Cu"]
    assert '(layer "In2.Cu")' in Path(board).read_text()


def test_zone_layers_are_checked(board):
    for layers, message in ((["F.Cu", "F.SilkS"], "not an enabled copper"), ([], "at least one")):
        with pytest.raises(ValueError, match=message):
            pcb.add_zone(board, "GND", layers, SQUARE)


def test_rule_area_gets_no_net(board):
    with pytest.raises(ValueError, match="rule area"):
        pcb.set_zone_net(board, uid(32), "GND")


# ── Curved tracks ───────────────────────────────────────────────────────────


@needs_pcbnew
def test_curved_tracks_can_be_deleted(board):
    result = server.pcb_delete_traces(board, [uid(12), uid(21), uid(999)])
    assert result == {"results": [True, False, False], "deleted_count": 1}  # 21 is a via
    dump = pcbnew_dump(board)
    assert set(dump["traces"]) == {uid(11)} and len(dump["vias"]) == 4


# ── Shared UUIDs and references ─────────────────────────────────────────────


@pytest.mark.parametrize("edit", [
    lambda p: server.pcb_delete_traces(p, [uid(1)]),
    lambda p: pcb.delete_by_uuid(p, uid(1)),
    lambda p: pcb.delete_by_uuid(p, uid(1001)),
])
def test_shared_uuid_is_reported_not_guessed(shared, edit):
    before = Path(shared).read_text()
    with pytest.raises(ValueError, match="shared by [23] items.*pcb_repair_uuids"):
        edit(shared)
    assert unchanged(shared, before)


def test_uuid_shared_with_another_type_is_no_problem(shared):
    assert server.pcb_delete_vias(shared, [uid(1001)])["deleted_count"] == 1
    assert len(pcb.read_pcb(shared).footprints[0].pads) == 2


@pytest.mark.parametrize("edit", [
    lambda p, ref: pcb.move_footprint(p, ref, 1, 1),
    lambda p, ref: pcb.flip_footprint(p, ref),
    lambda p, ref: pcb.assign_net_to_pad(p, ref, "1", "VCC"),
    lambda p, ref: pcb.delete_footprint(p, ref),
    lambda p, ref: pcb.delete_footprints_batch(p, [ref]),
])
def test_shared_reference_needs_the_uuid(tmp_path, edit):
    body = footprint("REF**", 100, 20, 20) + footprint("REF**", 200, 40, 20)
    path = fixtures.write(tmp_path / "r.kicad_pcb", fixtures.HEADER + body + ")\n")
    before = Path(path).read_text()
    with pytest.raises(ValueError, match=f"2 footprints.*{uid(100)}.*{uid(200)}"):
        edit(path, "REF**")
    assert unchanged(path, before)
    first = pcb.read_pcb(path).footprints[0]
    assert edit(path, uid(200))
    after = pcb.read_pcb(path).footprints
    assert after[0] == first and not unchanged(path, before)


def test_delete_footprint_checks_uuid_against_reference(board):
    with pytest.raises(ValueError, match="belongs to 'R2'"):
        pcb.delete_footprint(board, "R1", uid(200))
    assert pcb.delete_footprint(board, "R2", uid(200)) == {"deleted": True, "reference": "R2"}


# ── Repair ──────────────────────────────────────────────────────────────────


def all_uuids(path):
    text = re.sub(r"\(members[^)]*\)", "", Path(path).read_text())
    return re.findall(r'\(uuid "([^"]+)"\)', text)


def test_dry_run_reports_without_writing(shared):
    before = Path(shared).read_text()
    report = server.pcb_repair_uuids(shared, dry_run=True)
    assert report["renumbered"] == 7 and unchanged(shared, before)


@needs_pcbnew
def test_repair_gives_every_item_its_own_uuid(shared):
    before = pcbnew_dump(shared)
    first_pads = [p[0] for p in before["pads"][:2]]
    report = server.pcb_repair_uuids(shared)
    # The second footprint's 2 texts, courtyard and 2 pads, the via and a track
    assert report["renumbered_by_type"] == {
        "footprint text or property": 2, "pad": 2, "fp_rect": 1, "segment": 1, "via": 1}
    assert report["renumbered"] == 7 and report["shared_uuids"] == 6

    left = all_uuids(shared)
    assert sorted(u for u in set(left) if left.count(u) > 1) == [uid(5)]  # a dimension's text
    after = pcbnew_dump(shared)
    assert [p[0] for p in after["pads"][:2]] == first_pads
    assert len({p[0] for p in after["pads"]}) == 4
    assert [p[1:] for p in after["pads"]] == [p[1:] for p in before["pads"]]

    via, = after["vias"]
    assert report["group_members_remapped"] == 1
    assert after["groups"]["clear"] == sorted([via, uid(100)])
    assert after["groups"]["vague"] == sorted([uid(1), uid(200)])
    assert len(report["warnings"]) == 1 and "'vague'" in report["warnings"][0]

    assert server.pcb_delete_traces(shared, [uid(1)])["deleted_count"] == 1


def test_repair_leaves_a_sound_board_alone(board):
    before = Path(board).read_text()
    report = server.pcb_repair_uuids(board)
    assert report["renumbered"] == 0 and report["warnings"] == []
    assert unchanged(board, before)


def test_repair_reads_kicad_5_timestamps(tmp_path):
    body = "".join(f'(segment (start {x} 9) (end 30 9) (width 0.2) (layer "F.Cu") (net 2) ({u}))'
                   for x, u in ((1, "tstamp 5A0C8B2F"), (2, "tstamp 5a0c8b2f"),
                                (3, 'uuid "00000000-0000-0000-0000-00005a0c8b2f"')))
    path = fixtures.write(tmp_path / "old.kicad_pcb", fixtures.HEADER + body + ")")
    assert server.pcb_repair_uuids(path)["renumbered"] == 2
    ids = [t.uuid for t in pcb.read_pcb(path).traces]
    assert ids[0] == "5A0C8B2F" and len({i.lower() for i in ids}) == 3


def test_repair_warns_about_drc_exclusions(shared):
    exclusions = [f"clearance|1|2|{uid(1)}|{uid(77)}", f"clearance|1|2|{uid(78)}|{uid(77)}"]
    Path(shared).with_suffix(".kicad_pro").write_text(json.dumps(
        {"board": {"design_settings": {"drc_exclusions": exclusions}}}))
    warnings = server.pcb_repair_uuids(shared)["warnings"]
    assert any(w.startswith("1 DRC exclusions") for w in warnings)
