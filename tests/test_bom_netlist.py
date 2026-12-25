"""BOM generation, BOM CSV import, and the compact netlist."""

import csv
import re

import pytest

from kicad_mcp import bom, cli, netlist, schematic, server
from tests.conftest import needs_kicad_cli, needs_symbol_libs

R0603 = "Resistor_SMD:R_0603_1608Metric"


def _set_flag(path, ref, flag, value):
    """Set dnp / in_bom of a placed symbol."""
    text = path.read_text()
    at = text.rindex(f"({flag} ", 0, text.index(f'"Reference" "{ref}"'))
    path.write_text(text[:at] + re.sub(r"yes|no", value, text[at:], count=1))


def _rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def bom_schematic(tmp_path):
    path = tmp_path / "b.kicad_sch"
    for i, (ref, value) in enumerate([("R1", "10k"), ("R10", "10k"), ("R2", "10k"),
                                      ("R3", "10k"), ("R4", "10k"), ("R5", "1k")]):
        schematic.place_symbol(str(path), "Device:R", ref, value, R0603, 50.8 + 25.4 * i, 63.5)
    for ref, name in (("R1", "LCSC"), ("R2", "LCSC Part Number"), ("R10", "JLCPCB Part #")):
        schematic.set_symbol_property(str(path), ref, name, "C25804")
    schematic.set_symbol_property(str(path), "R5", "MPN", "RC0603FR-071KL")
    _set_flag(path, "R3", "dnp", "yes")
    _set_flag(path, "R4", "in_bom", "no")
    return path


@needs_kicad_cli
@needs_symbol_libs
def test_schematic_bom_groups_and_honours_flags(bom_schematic, tmp_path):
    out = tmp_path / "out" / "bom.csv"
    report = server.schematic_export_bom(str(bom_schematic), str(out))
    rows = _rows(out)
    assert [(r["Reference"], r["Quantity"], r["LCSC Part Number"]) for r in rows] == [
        ("R1,R2,R10", "3", "C25804"), ("R5", "1", "")]
    assert rows[1]["Manufacturer Part Number"] == "RC0603FR-071KL"
    assert report["bom_lines"] == 2 and report["bom_missing_lcsc"] == ["R5"]

    server.schematic_export_bom(str(bom_schematic), str(out), include_dnp=True)
    assert {r["Reference"]: r["DNP"] for r in _rows(out)}["R3"] == "DNP"
    # What we write can be read back, flags included
    assert {r for p in bom.read_csv(str(out)) if p.dnp for r in p.refs} == {"R3"}

    server.schematic_export_bom(str(bom_schematic), str(out), format="pcbway")
    assert _rows(out)[1]["Manufacturer Part"] == "RC0603FR-071KL"


@pytest.mark.parametrize("name, value, expected", [
    ("LCSC", "C1", "C1"), ("LCSC Part", "c25804", "C25804"), ("lcsc_part_number", "C2", "C2"),
    ("JLCPCB Part #", "C3", "C3"), ("LCSC#", "C4", "C4"), ("JLC", "C5", "C5"),
    ("LCSC Part No.", "C6", "C6"), ("LCSC Stock", "C7", ""), ("LCSC", "yes", ""),
    ("Value", "C8", ""),
])
def test_lcsc_field_names(name, value, expected):
    part = bom.from_components([netlist.Component("R1", "10k", "", {"MPN": "X", name: value})])[0]
    assert part.lcsc == expected and part.mpn == "X"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252"])
def test_bom_csv_variants(tmp_path, encoding):
    path = tmp_path / "bom.csv"
    path.write_bytes('Reference,Value,Footprint,LCSC\n"R1, R2",10µ,R,C1\nC1-C3 C7,1u,C,C2\n'
                     .encode(encoding))
    first, second = bom.read_csv(str(path))
    assert first.refs == ["R1", "R2"] and first.value == "10µ" and first.lcsc == "C1"
    assert second.refs == ["C1", "C2", "C3", "C7"]

    path.write_text("Designator;Comment;Footprint;LCSC Part #\nR1,R2;10k;R;C9\n")
    assert bom.read_csv(str(path)) == [
        bom.Part(refs=["R1", "R2"], value="10k", footprint="R", lcsc="C9")]


def test_bom_csv_without_designators_is_an_error(tmp_path):
    path = tmp_path / "bom.csv"
    path.write_text("Value,LCSC\n10k,C1\n")
    with pytest.raises(ValueError, match="no designator column"):
        bom.read_csv(str(path))


@needs_kicad_cli
@needs_symbol_libs
def test_compact_netlist(tmp_path):
    path = tmp_path / "n.kicad_sch"
    schematic.place_symbol(str(path), "Device:R", "R1", "10k", "", 63.5, 63.5)
    schematic.place_symbol(str(path), "Device:LED", "D1", "red", "", 88.9, 63.5)
    (cathode,) = [p for p in schematic.get_pin_positions(str(path), "D1") if p["pin_number"] == "1"]
    schematic.add_label(str(path), "SDA", 63.5, 59.69)
    schematic.add_label(str(path), "SDA", cathode["x"], cathode["y"])

    result = server.get_netlist(str(path), format="compact")
    assert result["nets"] == {
        "/SDA": [{"ref": "D1", "pin": "1", "function": "K"}, {"ref": "R1", "pin": "1"}]}
    assert result["net_count"] == 1
    assert result["unconnected_pins"] == [
        {"ref": "D1", "pin": "2", "function": "A"}, {"ref": "R1", "pin": "2"}]

    assert list(server.get_netlist(str(path), net="sda")["nets"]) == ["/SDA"]
    only_r1 = server.get_netlist(str(path), ref="R1")
    assert list(only_r1["nets"]) == ["/SDA"] and len(only_r1["unconnected_pins"]) == 2 - 1
    with pytest.raises(ValueError, match="No net"):
        server.get_netlist(str(path), net="SCL")
    with pytest.raises(ValueError, match="No component"):
        server.get_netlist(str(path), ref="R7")

    default = server.get_netlist(str(path))
    assert default.startswith("(export") and '(ref "R1")' in default
    assert cli.load_netlist(str(path)).components[1].ref == "R1"


def test_net_filter_treats_brackets_literally():
    data = netlist.Netlist(nets={"/D[0]": [], "/D[1]": [], "/cpu/D[0]": [], "/D0": []})
    assert list(netlist.compact(data, net="D[0]")["nets"]) == ["/D[0]", "/cpu/D[0]"]
    assert list(netlist.compact(data, net="/D[?]")["nets"]) == ["/D[0]", "/D[1]"]
