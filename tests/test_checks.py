"""ERC and DRC results, compared with what KiCad itself reports."""

import copy
import json
import re
import subprocess

import pytest

from kicad_mcp import checks, cli, pcb, schematic, server
from kicad_mcp.types import Point
from tests.conftest import KICAD_CLI, KICAD_MAJOR, needs_footprint_libs, needs_kicad_cli, needs_symbol_libs

SHEET = """
	(sheet (at 100 40) (size 20 20)
		(uuid "aaaaaaaa-0000-4000-8000-000000000001")
		(property "Sheetname" "child" (at 100 39 0) (effects (font (size 1.27 1.27))))
		(property "Sheetfile" "child.kicad_sch" (at 100 61 0) (effects (font (size 1.27 1.27))))
	)
"""


def _add_sheet(root_path):
    """Make child.kicad_sch a sub sheet of a schematic."""
    text = root_path.read_text()
    at = text.rstrip().rindex(")")
    root_path.write_text(text[:at] + SHEET + ")\n")


@pytest.fixture
def two_sheets(tmp_path):
    """Root sheet with a loose resistor and wire, child sheet with a loose capacitor."""
    root, child = tmp_path / "top.kicad_sch", tmp_path / "child.kicad_sch"
    schematic.place_symbol(str(root), "Device:R", "R1", "10k", "", 63.5, 63.5)
    schematic.add_wire(str(root), [(20.32, 20.32), (30.48, 20.32)])
    schematic.place_symbol(str(child), "Device:C", "C1", "100n", "", 127, 50.8)
    _add_sheet(root)
    return root


def _raw_erc(path):
    report = path.with_suffix(".json")
    subprocess.run([KICAD_CLI, "sch", "erc", "--format", "json", "--severity-all",
                    "-o", str(report), str(path)], check=True, capture_output=True)
    return json.loads(report.read_text())


def _all_locations(violations):
    return sorted((i.location.x, i.location.y) for v in violations for i in v.items)


@needs_kicad_cli
@needs_symbol_libs
def test_erc_locations_match_kicads_text_report(two_sheets):
    """The text report has the right units, unlike the JSON of KiCad 8."""
    violations = cli.run_erc(str(two_sheets))
    text = two_sheets.with_suffix(".rpt")
    subprocess.run([KICAD_CLI, "sch", "erc", "--format", "report", "--severity-all",
                    "-o", str(text), str(two_sheets)], check=True, capture_output=True)
    expected = sorted((float(x), float(y)) for x, y in
                      re.findall(r"@\(([-\d.]+) mm, ([-\d.]+) mm\)", text.read_text()))
    assert expected and _all_locations(violations) == expected

    pins = {(p.location.x, p.location.y) for v in violations for p in v.items
            if "R1 Pin" in p.description}
    assert pins == {(63.5, 59.69), (63.5, 67.31)}
    assert all(v.location == v.items[0].location for v in violations if v.items)
    wire = next(i for v in violations for i in v.items if "Wire" in i.description)
    assert wire.description.endswith("length 10.16 mm")


@needs_kicad_cli
@needs_symbol_libs
def test_erc_reports_type_and_sheet(two_sheets):
    violations = cli.run_erc(str(two_sheets))
    on = {i.description.split()[1]: v for v in violations for i in v.items if " Pin " in i.description}
    assert on["R1"].sheet == "/" and on["C1"].sheet == "/child/"
    assert on["C1"].type == "pin_not_connected"
    assert on["C1"].items[0].uuid


@needs_kicad_cli
@needs_symbol_libs
@pytest.mark.parametrize("version", ["8.0.9", "9.0.0"])
def test_erc_locations_that_are_right_already_are_kept(two_sheets, version):
    """A KiCad that reports real mm must not be corrected, whatever its version."""
    wrong = _raw_erc(two_sheets)
    if KICAD_MAJOR >= 10:  # it gets them right
        for item in (i for s in wrong["sheets"] for v in s["violations"] for i in v["items"]):
            item["pos"] = {k: n / 100 for k, n in item["pos"].items()}
    right = copy.deepcopy(wrong)
    right["kicad_version"] = wrong["kicad_version"] = version
    for sheet in right["sheets"]:
        for v in sheet["violations"]:
            for item in v["items"]:
                item["pos"] = {k: round(n * 100, 4) for k, n in item["pos"].items()}
    kept = checks.parse_erc(right, str(two_sheets))
    corrected = checks.parse_erc(wrong, str(two_sheets))
    assert _all_locations(kept) == _all_locations(corrected)
    assert (63.5, 59.69) in _all_locations(kept)


def test_erc_scale_falls_back_to_version():
    def report(version):
        item = {"description": "x", "uuid": "u", "pos": {"x": 1.0, "y": 2.0}}
        return {"kicad_version": version, "sheets": [
            {"path": "/", "violations": [{"type": "t", "severity": "error", "items": [item]}]}]}
    assert checks.parse_erc(report("8.0.9"), "gone.kicad_sch")[0].location == Point(100, 200)
    assert checks.parse_erc(report("9.0.1"), "gone.kicad_sch")[0].location == Point(1, 2)


def _board_with_two_resistors(path):
    pcb.set_board_outline(str(path), [(0, 0), (40, 0), (40, 30), (0, 30)])
    for ref, x in (("R1", 10), ("R2", 25)):
        pcb.place_footprint(str(path), "Resistor_SMD:R_0603_1608Metric", ref, "10k", x, 10)
        pcb.assign_net_to_pad(str(path), ref, "1", "NETA")


@needs_kicad_cli
@needs_symbol_libs
@needs_footprint_libs
def test_drc_reports_all_categories(tmp_path):
    board, sch = tmp_path / "b.kicad_pcb", tmp_path / "b.kicad_sch"
    _board_with_two_resistors(board)
    pcb.place_footprint(str(board), "Resistor_SMD:R_0603_1608Metric", "R3", "10k", 25.4, 10)
    schematic.place_symbol(str(sch), "Device:R", "R9", "10k", "", 63.5, 63.5)

    result = server.pcb_run_drc(str(board))
    assert result["parity_checked"] is True and result["parity_note"] is None
    assert set(result["counts"]["by_category"]) == {"violation", "unconnected", "parity"}
    by_type = {v["type"]: v for v in result["violations"]}
    assert by_type["missing_footprint"]["category"] == "parity"
    assert "R9" in by_type["missing_footprint"]["message"]
    unconnected = by_type["unconnected_items"]
    assert unconnected["category"] == "unconnected" and len(unconnected["items"]) == 2
    xs = sorted(i["location"]["x"] for i in unconnected["items"])
    assert xs == pytest.approx([9.175, 24.175])
    assert result["count"] == sum(result["counts"]["by_category"].values())


@needs_kicad_cli
@needs_footprint_libs
def test_drc_says_when_parity_was_not_checked(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    _board_with_two_resistors(board)
    result = server.pcb_run_drc(str(board))
    assert not result["parity_checked"] and "no schematic" in result["parity_note"]

    # A broken schematic makes kicad-cli give up on the board as well
    (tmp_path / "b.kicad_sch").write_text("garbage")
    broken = server.pcb_run_drc(str(board))
    assert not broken["parity_checked"] and "failed" in broken["parity_note"]
    assert broken["count"] == result["count"] > 0


@needs_kicad_cli
@pytest.mark.parametrize("run, name", [(cli.run_erc, "x.kicad_sch"), (cli.run_drc, "x.kicad_pcb")])
def test_unloadable_file_is_an_error(tmp_path, run, name):
    path = tmp_path / name
    with pytest.raises(FileNotFoundError):
        run(str(path))
    path.write_text("garbage")
    with pytest.raises(RuntimeError, match="failed.*(load|Expecting)"):
        run(str(path))


def test_timeout_and_silent_failure_are_clear_errors(tmp_path, fake_kicad_cli):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    fake_kicad_cli("exec sleep 20")
    with pytest.raises(RuntimeError, match="DRC timed out after 0.2 s"):
        cli.run_drc(str(board), timeout=0.2)
    fake_kicad_cli("exit 7")
    with pytest.raises(RuntimeError, match="exit code 7"):
        cli.export_3d(str(board), str(tmp_path / "b.step"))
    fake_kicad_cli("exit 0")
    with pytest.raises(RuntimeError, match="wrote no output"):
        cli.export_3d(str(board), str(tmp_path / "b.step"))


def _violations():
    report = {
        "violations": [
            {"type": "silk", "severity": "warning", "description": "w", "items": []},
            {"type": "clearance", "severity": "error", "description": "e", "items": []},
            {"type": "clearance", "severity": "error", "excluded": True, "items": []},
        ],
        "unconnected_items": [{"type": "unconnected_items", "severity": "error", "items": []}],
        "schematic_parity": [{"type": "extra_footprint", "severity": "warning", "items": []}],
    }
    return checks.parse_drc(report)


def test_summary_filters_but_counts_everything():
    everything = checks.summarize(_violations())
    assert [v["severity"] for v in everything["violations"]] == [
        "error", "error", "warning", "warning", "exclusion"]
    assert everything["truncated"] is False

    result = checks.summarize(_violations(), severity="error", limit=1)
    assert (result["count"], result["matching"], result["returned"]) == (5, 2, 1)
    assert result["truncated"] is True
    assert result["counts"] == everything["counts"]
    assert result["counts"]["by_severity"] == {"warning": 2, "error": 2, "exclusion": 1}
    assert result["counts"]["by_type"]["clearance"] == 2

    assert checks.summarize(_violations(), types=["silk"])["matching"] == 1
    assert checks.summarize(_violations(), category="parity")["matching"] == 1
    assert checks.summarize(_violations(), limit=0)["returned"] == 5
    with pytest.raises(ValueError, match="severity"):
        checks.summarize(_violations(), severity="errors")
    with pytest.raises(ValueError, match="category"):
        checks.summarize(_violations(), category="drc")
