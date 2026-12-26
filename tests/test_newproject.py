"""Tests for creating projects, registering libraries, fab presets and reading rules back."""

import json
import shutil
from pathlib import Path

import pytest

from kicad_mcp import cli, fab, libtables, newproject, pcb, project, schematic, server, sync
from tests.conftest import (
    KICAD_MAJOR, needs_footprint_libs, needs_kicad_cli, needs_pcbnew, needs_symbol_libs,
)

R0805 = "Resistor_SMD:R_0805_2012Metric"


@pytest.fixture
def pro(tmp_path):
    path = str(tmp_path / "amp" / "amp.kicad_pro")
    newproject.create_project(path, outline=newproject.rectangle(40, 30))
    return path


class TestCreate:
    @needs_kicad_cli
    @needs_symbol_libs
    @needs_footprint_libs
    def test_schematic_to_board_without_violations(self, pro):
        sch, board = (str(Path(pro).with_suffix(s)) for s in (".kicad_sch", ".kicad_pcb"))
        assert cli.run_erc(sch) == [] and cli.run_drc(board) == []
        for ref, x in (("R1", 101.6), ("R2", 127)):
            schematic.place_symbol(sch, "Device:R", ref, "1k", R0805, x, 101.6)
        for y in (97.79, 105.41):
            schematic.add_wire(sch, [(101.6, y), (127, y)])
        assert cli.run_erc(sch) == []
        assert sync.sync_from_schematic(sch, board)["added_footprints"] == ["R1", "R2"]
        assert [v for v in cli.run_drc_with_parity(board)[0] if v.category == "parity"] == []

    @needs_kicad_cli
    def test_non_ascii_name(self, tmp_path):
        result = newproject.create_project(str(tmp_path / "Verstärker 2.kicad_pro"))
        assert cli.run_erc(result["schematic"]) == []
        assert json.loads(Path(result["project"]).read_text(encoding="utf-8"))["meta"][
            "filename"] == "Verstärker 2.kicad_pro"

    @needs_pcbnew
    def test_layers_and_preset(self, tmp_path):
        result = newproject.create_project(str(tmp_path / "a.kicad_pro"), 4, fab_preset="jlcpcb-4layer")
        copper = [layer.name for layer in pcb.read_pcb(result["board"]).layers
                  if layer.name.endswith(".Cu")]
        assert copper == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
        assert project.get_design_rules(result["project"])["rules"]["min_track_width"] == 0.09

    @pytest.mark.parametrize("suffix", [".kicad_pro", ".kicad_sch", ".kicad_pcb"])
    def test_existing_design_is_left_alone(self, tmp_path, suffix):
        existing = tmp_path / f"a{suffix}"
        existing.write_text("mine")
        with pytest.raises(FileExistsError, match=f"a{suffix} already"):
            newproject.create_project(str(tmp_path / "a.kicad_pro"))
        assert [p.name for p in tmp_path.iterdir()] == [existing.name]
        assert existing.read_text() == "mine"

    @pytest.mark.parametrize("kwargs, message", [
        ({"copper_layers": 3}, "even number"), ({"copper_layers": 34}, "even number"),
        ({"outline": [(0, 0), (1, 1)]}, "outline"), ({"fab_preset": "acme"}, "jlcpcb-2layer"),
    ])
    def test_bad_arguments_create_nothing(self, tmp_path, kwargs, message):
        with pytest.raises(ValueError, match=message):
            newproject.create_project(str(tmp_path / "new" / "a.kicad_pro"), **kwargs)
        assert list(tmp_path.iterdir()) == []


def test_create_tool(tmp_path):
    result = server.project_create(str(tmp_path / "a.kicad_pro"), board_width=40, board_height=30)
    xs, ys = zip(*[(p.x, p.y) for p in pcb.read_pcb(result["board"]).board_outline])
    assert (min(xs), max(xs), min(ys), max(ys)) == (50, 90, 50, 80)
    with pytest.raises(ValueError, match="both"):
        server.project_create(str(tmp_path / "b.kicad_pro"), board_width=40)
    with pytest.raises(ValueError, match="not both"):
        server.project_create(str(tmp_path / "b.kicad_pro"), board_width=40, board_height=30,
                              outline_points=[[0, 0], [1, 0], [1, 1]])


class TestAddLibrary:
    def _footprints(self, folder, name="mine"):
        lib = folder / f"{name}.pretty"
        lib.mkdir(parents=True)
        shutil.copy(libtables.footprint_dir() / "Resistor_SMD.pretty" / "R_0805_2012Metric.kicad_mod",
                    lib / "R_X.kicad_mod")
        return lib

    @needs_footprint_libs
    @needs_kicad_cli
    def test_footprints_are_found_by_kicad(self, pro):
        """DRC compares each footprint with its library, so it tells whether KiCad found it."""
        lib = self._footprints(Path(pro).parent / "lib")
        board = str(Path(pro).with_suffix(".kicad_pcb"))
        result = newproject.add_library(pro, str(lib), description='My "parts"')
        assert result["status"] == "added" and result["uri"] == "${KIPRJMOD}/lib/mine.pretty"
        pcb.place_footprint(board, "mine:R_X", "R1", "1k", 70, 65)
        assert not [v for v in cli.run_drc(board) if v.type.startswith("lib_footprint")]
        Path(result["table"]).unlink()
        assert [v for v in cli.run_drc(board) if v.type.startswith("lib_footprint")]

    @needs_symbol_libs
    @needs_footprint_libs
    @needs_kicad_cli
    def test_symbols_are_found_by_kicad(self, pro):
        shutil.copy(libtables.symbol_dir() / "Device.kicad_sym", Path(pro).parent / "parts.kicad_sym")
        assert newproject.add_library(pro, "parts.kicad_sym")["kind"] == "symbol"
        sch = str(Path(pro).with_suffix(".kicad_sch"))
        schematic.place_symbol(sch, "parts:R", "R1", "1k", "", 101.6, 101.6)
        assert "lib_symbol_issues" not in {v.type for v in cli.run_erc(sch)}

    @needs_footprint_libs
    def test_other_rows_keep_their_text(self, pro):
        table = Path(pro).parent / "fp-lib-table"
        table.write_text('(fp_lib_table\n  (version 7)\n  (lib (name "x")(type "KiCad")(uri "/x.pretty")'
                         '(options "")(descr "(")(disabled))\n)\n')
        before = table.read_text()
        newproject.add_library(pro, str(self._footprints(Path(pro).parent)))
        assert table.read_text().startswith(before.removesuffix(")\n"))
        assert [lib.name for lib in libtables.list_all("footprint", Path(pro).parent)[0]
                if lib.source == "project"] == ["x", "mine"]

    @needs_footprint_libs
    def test_same_name(self, pro, tmp_path):
        first, second = (self._footprints(tmp_path / d) for d in ("one", "two"))
        newproject.add_library(pro, str(first))
        assert newproject.add_library(pro, str(first))["status"] == "unchanged"
        with pytest.raises(ValueError, match="already has a footprint library 'mine'"):
            newproject.add_library(pro, str(second))
        assert newproject.add_library(pro, str(second), replace=True)["status"] == "replaced"
        assert libtables.resolve_library("footprint", "mine", Path(pro).parent).path == second

    @needs_footprint_libs
    def test_hiding_an_installed_library_is_noted(self, pro, tmp_path):
        lib = self._footprints(tmp_path, "Resistor_SMD")
        assert "hides KiCad's own" in newproject.add_library(pro, str(lib))["note"]

    def test_errors(self, pro, tmp_path):
        (tmp_path / "a.kicad_sym").write_text("(kicad_sch)")
        (tmp_path / "ok.kicad_sym").write_text("(kicad_symbol_lib)")
        for path, name, error, message in (
            ("no.kicad_sym", None, FileNotFoundError, "Library not found"),
            (str(tmp_path / "a.kicad_sym"), None, ValueError, "not a KiCad symbol library"),
            (pro, None, ValueError, "expected a .kicad_sym"),
            (str(tmp_path / "ok.kicad_sym"), "a:b", ValueError, "nickname"),
        ):
            with pytest.raises(error, match=message):
                newproject.add_library(pro, path, name)
        assert not (Path(pro).parent / "sym-lib-table").exists()


class TestFabPreset:
    @needs_kicad_cli
    def test_drc_applies_it(self, pro):
        board = str(Path(pro).with_suffix(".kicad_pcb"))
        pcb.add_trace(board, "A", "F.Cu", 0.095, [(60, 60), (70, 60)])
        if KICAD_MAJOR < 10:  # whose own limit is 0.2 mm
            assert "track_width" not in {v.type for v in cli.run_drc(board)}
        fab.apply_preset(pro, "jlcpcb-2layer")
        assert "track_width" in {v.type for v in cli.run_drc(board)}
        fab.apply_preset(pro, "jlcpcb-4layer")
        assert "track_width" not in {v.type for v in cli.run_drc(board)}

    def test_net_classes_below_the_limits_are_listed(self, pro):
        assert fab.apply_preset(pro, "jlcpcb-2layer")["net_classes_below_limits"] == []
        project.set_net_class(pro, "Fine", clearance=0.08)
        assert fab.apply_preset(pro, "jlcpcb-2layer")["net_classes_below_limits"] == [
            {"net_class": "Fine", "setting": "clearance", "value": 0.08, "minimum": 0.1}]

    def test_values_are_within_kicads_ranges(self):
        for preset in fab.PRESETS.values():
            for key, value in preset.rules.items():
                assert project._check_design_rule(key, value) == value


class TestReadingBack:
    @needs_pcbnew
    def test_design_rule_defaults_are_kicads(self, tmp_path):
        """A project saved by pcbnew has every constraint written out."""
        board = str(tmp_path / "b.kicad_pcb")
        cli._run_pcbnew(f"import pcbnew; pcbnew.SaveBoard({board!r}, pcbnew.NewBoard({board!r}))")
        stored = json.loads(Path(board).with_suffix(".kicad_pro").read_text())
        rules = stored["board"]["design_settings"]["rules"]
        assert project._default_rules() == {k: rules[k] for k in project.DESIGN_RULE_KEYS}

    def test_design_rules(self, pro):
        project.set_design_rules(pro, {"min_clearance": 0.15})
        result = project.get_design_rules(pro)
        assert result["rules"]["min_clearance"] == 0.15 and result["rules"]["min_via_diameter"] == 0.5
        assert "min_clearance" not in result["defaults"] and "min_via_diameter" in result["defaults"]

    def test_custom_rules(self, pro):
        assert project.get_custom_rules(pro)["exists"] is False
        text = ('# keep (this comment\n(rule "hv gap"\n  (condition "A.NetClass == \'HV\'")\n  (layer outer)\n'
                '  (severity warning)\n  (constraint clearance (min 1.5mm))\n'
                '  (constraint disallow track via))')
        project.set_custom_rules(pro, text)
        result = project.get_custom_rules(pro)
        assert result["text"].count("(version 1)") == 1 and "# keep" in result["text"]
        assert result["rules"] == [{
            "name": "hv gap", "condition": "A.NetClass == 'HV'", "layer": "outer", "severity": "warning",
            "constraints": ["clearance (min 1.5mm)", "disallow track via"]}]

    @needs_kicad_cli
    def test_comment_before_the_version(self, pro):
        """A second version line made KiCad reject the whole file."""
        project.set_custom_rules(pro, '# mine\n(version 1)\n(rule "w" (constraint track_width (min 1mm)))')
        assert project.get_custom_rules(pro)["text"].count("(version") == 1
        board = str(Path(pro).with_suffix(".kicad_pcb"))
        pcb.add_trace(board, "A", "F.Cu", 0.5, [(60, 60), (70, 60)])
        assert "track_width" in {v.type for v in cli.run_drc(board)}

    def test_delete_net_class(self, pro):
        project.set_net_class(pro, "Power", ["VCC", "GND"], track_width=0.5)
        project.set_net_class(pro, "Fast", ["CLK"])
        assert project.delete_net_class(pro, "Power") == {"deleted": "Power", "patterns": ["VCC", "GND"]}
        left = project.list_net_classes(pro)
        assert [c["name"] for c in left["classes"]] == ["Default", "Fast"]
        assert left["patterns"] == [{"netclass": "Fast", "pattern": "CLK"}]
        for name, message in (("Power", "there are: Default, Fast"), ("Default", "can't be deleted")):
            with pytest.raises(ValueError, match=message):
                project.delete_net_class(pro, name)
