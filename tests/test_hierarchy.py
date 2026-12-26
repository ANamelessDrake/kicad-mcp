"""Hierarchical designs: references per sheet use, annotation, renaming."""

import re
import shutil
from pathlib import Path

import pytest

from kicad_mcp import cli, schematic
from kicad_mcp.hierarchy import find_designs
from kicad_mcp.schematic import list_symbols, read_schematic
from kicad_mcp.sexp_parser import parse, parse_file, write_file
from tests.conftest import needs_kicad_cli, needs_symbol_libs
from tests.schematic_helpers import (
    BAR_PART,
    LEFT_UUID,
    ROOT_UUID,
    SUB_UUID,
    make_design,
    nets,
    place,
)

DEMO = Path("/usr/share/kicad/demos/complex_hierarchy")


@pytest.fixture
def design(tmp_path):
    return make_design(tmp_path)


def components(root):
    """(reference, value) of every part in the design as KiCad sees it."""
    return sorted((c.ref, c.value) for c in cli.load_netlist(root).components)


def old_style(path, reference, x=0, y=0):
    """Add a part like this server used to: its only instance path is the file's own."""
    place(path, reference, x, y)
    root = parse_file(path)
    sym = root.find_all("symbol")[-1]
    sym.remove_child(sym.find("instances"))
    sym.append(parse(f'(instances (project "sub" (path "/{SUB_UUID}" '
                     f'(reference "{reference}") (unit 1))))'))
    write_file(path, root)


class TestFindDesigns:
    def test_sheet_uses(self, design):
        root, sub = design
        (found,) = find_designs(sub)
        assert found.project == "design"
        assert [u.name for u in found.uses_of(sub)] == ["/left/", "/right/"]
        assert found.uses_of(sub)[0].path == f"/{ROOT_UUID}/{LEFT_UUID}"

    def test_sheet_in_a_subfolder(self, tmp_path):
        root, sub = make_design(tmp_path, "sheets")
        assert len(find_designs(sub)[0].uses_of(sub)) == 2

    def test_without_a_project_file(self, design):
        root, sub = design
        Path(root).with_suffix(".kicad_pro").unlink()
        (found,) = find_designs(sub)
        assert (found.project, len(found.uses_of(sub))) == ("design", 2)

    def test_unrelated_schematic_is_its_own_root(self, design, tmp_path):
        other = tmp_path / "other.kicad_sch"
        shutil.copy(design[1], other)
        (found,) = find_designs(other)
        assert (found.project, [u.path for u in found.uses]) == ("other", [f"/{SUB_UUID}"])

    @needs_kicad_cli
    def test_two_projects_sharing_a_sheet(self, design, tmp_path):
        root, sub = design
        text = Path(root).read_text().replace(ROOT_UUID, "44444444" + ROOT_UUID[8:])
        (tmp_path / "second.kicad_sch").write_text(text)
        (tmp_path / "second.kicad_pro").write_text("{}")
        place(sub, "P1", 25.4, 25.4)
        for name in ("design", "second"):
            assert components(str(tmp_path / f"{name}.kicad_sch")) == [("P1", "P"), ("P2", "P")]

    def test_sheet_that_contains_itself(self, design):
        root, sub = design
        content = parse_file(sub)
        sheet = parse_file(root).find("sheet")
        content.append(sheet)
        write_file(sub, content)
        assert len(find_designs(sub)[0].uses) == 3


@needs_kicad_cli
class TestPlacing:
    def test_each_use_gets_its_own_reference(self, design):
        root, sub = design
        result = place(sub, "P1", 25.4, 25.4)
        assert list(result["references"].values()) == [{"/left/": "P1", "/right/": "P2"}]
        assert components(root) == [("P1", "P"), ("P2", "P")]

    def test_reference_taken_on_another_sheet(self, design):
        root, sub = design
        place(root, "P1", 25.4, 25.4)
        before = Path(sub).read_text()
        with pytest.raises(ValueError, match="already placed.*sheet /"):
            place(sub, "P1", 25.4, 25.4)
        assert Path(sub).read_text() == before
        place(sub, "P3", 25.4, 25.4)
        assert components(root) == [("P1", "P"), ("P2", "P"), ("P3", "P")]

    @needs_symbol_libs
    def test_units_stay_together_in_each_use(self, design):
        root, sub = design
        for unit in (1, 2):
            place(sub, "U1", 25.4 * unit, 25.4, "Amplifier_Operational:LM358", unit=unit)
        assert components(root) == [("U1", "LM358"), ("U2", "LM358")]
        for sym in read_schematic(sub).symbols:
            assert sym.references == {"/left/": "U1", "/right/": "U2"}

    def test_connects_through_the_sheet_pin(self, design):
        root, sub = design
        place(sub, "P1", 50.8, 50.8)
        place(root, "P5", 76.2, 55.88)
        schematic.add_wire(root, [(76.2, 55.88), (101.6, 55.88)])
        assert nets(root) == [{"P1.1", "P5.1"}]


@needs_kicad_cli
class TestAnnotate:
    def test_avoids_numbers_on_other_sheets(self, design):
        root, sub = design
        place(root, "P1", 25.4, 25.4)
        place(sub, "P?", 25.4, 25.4)
        assert schematic.annotate(sub) == {"changes": {"P": ["P2", "P3"]}}
        assert components(root) == [("P1", "P"), ("P2", "P"), ("P3", "P")]

    def test_repairs_a_part_without_a_reference_per_use(self, design):
        root, sub = design
        old_style(sub, "P1")
        assert components(root) == [("P1", "P")] * 2  # both uses share it
        assert schematic.annotate(sub) == {"changes": {"P": ["P2"]}}
        assert components(root) == [("P1", "P"), ("P2", "P")]

    def test_whole_design(self, design):
        root, sub = design
        place(root, "P?", 25.4, 25.4)
        place(sub, "P?", 25.4, 25.4)
        result = schematic.annotate(root, whole_design=True)
        assert result == {"changes": {"P": ["P1", "P2", "P3"]}, "files": sorted((root, sub))}
        assert components(root) == [("P1", "P"), ("P2", "P"), ("P3", "P")]
        content = Path(root).read_text() + Path(sub).read_text()
        assert schematic.annotate(root, whole_design=True) == {"changes": {}}
        assert Path(root).read_text() + Path(sub).read_text() == content

    def test_only_the_given_sheet_by_default(self, design):
        root, sub = design
        place(sub, "P?", 25.4, 25.4)
        before = Path(sub).read_text()
        assert schematic.annotate(root) == {"changes": {}}
        assert Path(sub).read_text() == before


@needs_kicad_cli
class TestReferences:
    def test_lookup_by_the_reference_of_any_use(self, design):
        _, sub = design
        place(sub, "P1", 25.4, 25.4)
        (sym,) = list_symbols(sub)
        assert (sym["reference"], sym["references"]) == ("P1", {"/left/": "P1", "/right/": "P2"})
        assert schematic.get_pin_positions(sub, "P2") == schematic.get_pin_positions(sub, "P1")
        assert schematic.move_symbol(sub, "P2", 50.8, 25.4)
        assert schematic.set_symbol_property(sub, "P2", "Value", "X")["updated"]

    def test_rename_one_use(self, design):
        root, sub = design
        place(sub, "P1", 25.4, 25.4)
        assert schematic.set_symbol_property(sub, "P2", "Reference", "P7")["updated"]
        assert components(root) == [("P1", "P"), ("P7", "P")]
        assert schematic.set_symbol_property(sub, "P1", "Reference", "P5")["updated"]
        assert components(root) == [("P5", "P"), ("P7", "P")]

    def test_rename_to_one_used_on_another_sheet(self, design):
        root, sub = design
        place(root, "P9", 25.4, 25.4)
        place(sub, "P1", 25.4, 25.4)
        result = schematic.set_symbol_property(sub, "P1", "Reference", "P9")
        assert result == {"updated": False,
                          "error": "Reference 'P9' is already in use on sheet /"}

    def test_rename_a_shared_duplicate(self, design):
        root, sub = design
        old_style(sub, "P1")
        schematic.set_symbol_property(sub, "P1", "Reference", "P5")
        assert components(root) == [("P1", "P"), ("P5", "P")]

    @needs_symbol_libs
    def test_rename_follows_units_to_other_sheets(self, design):
        root, sub = design
        place(root, "U1", 25.4, 25.4, "Amplifier_Operational:LM358", unit=1)
        place(sub, "U1", 25.4, 25.4, "Amplifier_Operational:LM358", unit=2)
        result = schematic.set_symbol_property(root, "U1", "Reference", "U8")
        assert result["units"] == [1, 2] and result["files"] == sorted((root, sub))
        assert [ref for ref, _ in components(root)] == ["U2", "U8"]


@needs_kicad_cli
class TestRenameLabel:
    def _connected(self, design):
        root, sub = design
        place(sub, "P1", 50.8, 50.8)
        place(root, "P5", 101.6, 55.88)
        assert nets(root) == [{"P1.1", "P5.1"}]
        return root, sub

    def _erc_types(self, root):
        return {v.type for v in cli.run_erc(root)}

    @pytest.mark.parametrize("start", ["root", "sub"])
    def test_pin_and_label_change_together(self, design, start):
        root, sub = self._connected(design)
        result = schematic.rename_label(root if start == "root" else sub, "IN", "SIGNAL")
        assert result == {"renamed": 3, "files": sorted((root, sub))}
        assert nets(root) == [{"P1.1", "P5.1"}]
        assert "hier_label_mismatch" not in self._erc_types(root)
        assert [p.name for s in read_schematic(root).sheets for p in s.pins] == ["SIGNAL"] * 2

    def test_other_labels_stay(self, design):
        root, sub = design
        before = Path(root).read_text(), Path(sub).read_text()
        assert schematic.rename_label(root, "OUT", "X") == {"renamed": 0}
        assert (Path(root).read_text(), Path(sub).read_text()) == before

    def test_reports_global_labels_left_elsewhere(self, design):
        root, sub = design
        for path in design:
            schematic.add_global_label(path, "BUS", 25.4, 25.4)
        assert schematic.rename_label(root, "BUS", "X") == {
            "renamed": 1, "global_label_remains_in": [sub]}


@needs_kicad_cli
@pytest.mark.skipif(not DEMO.exists(), reason="KiCad demos not installed")
class TestKiCadDemo:
    @pytest.fixture
    def demo(self, tmp_path):
        folder = tmp_path / "demo"
        folder.mkdir()
        for path in DEMO.iterdir():
            if path.is_file():
                shutil.copyfile(path, folder / path.name)
        return str(folder / "complex_hierarchy.kicad_sch"), str(folder / "ampli_ht.kicad_sch")

    def test_resistor_in_a_sheet_used_twice(self, demo):
        root, sub = demo
        before = components(root)
        result = place(sub, "R100", 25.4, 180.34, "Device:R", value="1k")
        (refs,) = result["references"].values()
        assert refs["/ampli_ht_vertical/"] == "R100" != refs["/ampli_ht_horizontal/"]
        added = [c for c in components(root) if c not in before]
        assert added == sorted((ref, "1k") for ref in refs.values())

    def test_annotation_leaves_a_finished_design_alone(self, demo):
        root, sub = demo
        before = Path(root).read_bytes(), Path(sub).read_bytes()
        refs = components(root)
        schematic.annotate(root, whole_design=True)
        assert components(root) == refs
        assert "?" not in "".join(r for r, _ in refs)
        assert Path(sub).read_bytes() == before[1]

    def test_no_reference_is_used_twice(self, demo):
        root, sub = demo
        for i in range(3):
            place(sub, "R?", 25.4 + 12.7 * i, 180.34, "Device:R")
        schematic.annotate(sub)
        with_units = [
            (d.reference(sym, use), sym.find_value("unit"))
            for d in find_designs(root) for use, sym in d.symbols()
        ]
        assert len(with_units) == len(set(with_units))
        assert not any("?" in ref for ref, _ in components(root))

    def test_adding_a_wire_keeps_all_other_connections(self, demo):
        root, sub = demo
        before = nets(root)
        schematic.add_wire(sub, [(12.7, 190.5), (25.4, 190.5)])
        result = schematic.add_missing_junctions(sub)
        assert result == {"junctions_added": [], "wires_split": 0}
        assert nets(root) == before


def test_uuid_and_layout_survive_a_reused_sheet_edit(design):
    """Only the renamed entries of the file change."""
    _, sub = design
    place(sub, "P1", 25.4, 25.4)
    place(sub, "B1", 50.8, 25.4, BAR_PART)
    before = Path(sub).read_text().splitlines()
    schematic.set_symbol_property(sub, "P2", "Reference", "P70")
    after = Path(sub).read_text().splitlines()
    changed = [(a, b) for a, b in zip(before, after) if a != b]
    assert len(before) == len(after)
    assert [re.sub(r"\s", "", b) for _, b in changed] == ['(reference"P70")']
