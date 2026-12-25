"""Project settings of a design that has no .kicad_pro yet, and of one with non-ASCII text."""

import json
from pathlib import Path

import pytest

from kicad_mcp import cli, pcb, project
from tests.conftest import needs_kicad_cli


@pytest.fixture
def board(tmp_path):
    path = str(tmp_path / "b.kicad_pcb")
    pcb.set_board_outline(path, [(0, 0), (20, 0), (20, 20), (0, 20)])
    pcb.add_trace(path, "PWR", "F.Cu", 0.3, [(5, 5), (15, 5)])
    return path


def test_listing_gives_defaults_and_writes_nothing(board):
    assert [c["name"] for c in project.list_net_classes(board)["classes"]] == ["Default"]
    assert not Path(board).with_suffix(".kicad_pro").exists()


@needs_kicad_cli
def test_kicad_uses_the_settings_of_a_created_project(board):
    """These used to fail because nothing created the project file."""
    types = {v.type for v in cli.run_drc(board)}
    assert "track_width" not in types
    project.set_design_rules(board, {"min_track_width": 0.4})
    assert "track_width" in {v.type for v in cli.run_drc(board)}


def test_net_class_creates_the_project(board):
    project.set_net_class(board, "Power", ["PWR"], track_width=0.5)
    data = json.loads(Path(board).with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert [c["name"] for c in data["net_settings"]["classes"]] == ["Default", "Power"]
    assert data["meta"]["filename"] == "b.kicad_pro"


def test_no_design_at_all_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="no board or schematic of that name"):
        project.set_net_class(str(tmp_path / "typo.kicad_pcb"), "Power")
    assert list(tmp_path.iterdir()) == []


def test_non_ascii_text_is_written_as_kicad_does(board):
    """KiCad writes UTF-8; escapes made every such line differ."""
    pro = Path(board).with_suffix(".kicad_pro")
    text = json.dumps({"text_variables": {"Größe": "5 µm"}}, indent=2, ensure_ascii=False) + "\n"
    pro.write_text(text, encoding="utf-8")
    project.set_design_rules(board, {"min_clearance": 0.1})
    assert '"Größe": "5 µm"' in pro.read_text(encoding="utf-8")
