"""Net queries and open pins: answers come from kicad-cli."""

from pathlib import Path

import pytest

from kicad_mcp import netquery, schematic, server
from tests.conftest import needs_kicad_cli, needs_symbol_libs
from tests.schematic_helpers import BAR_PART, make_design, place

pytestmark = needs_kicad_cli


@pytest.fixture
def design(tmp_path):
    return make_design(tmp_path)


def refs(net):
    return [p["ref"] for p in net["pins"]]


class TestNetOfPin:
    def test_follows_a_sheet_pin(self, design):
        root, sub = design
        place(sub, "P1", 50.8, 50.8)
        place(root, "P5", 101.6, 55.88)
        assert refs(netquery.net_of_pin(root, "P5", "1")) == ["P1", "P5"]
        assert refs(netquery.net_of_pin(sub, "P1", "1")) == ["P1", "P5"]
        assert refs(netquery.net_of_pin(sub, "P2", "1")) == ["P2"]

    def test_unconnected_pin(self, design):
        root, _ = design
        place(root, "P5", 25.4, 25.4)
        assert netquery.net_of_pin(root, "P5", "1")["net"] is None


class TestNetAtPoint:
    def test_middle_of_a_wire(self, design):
        root, _ = design
        place(root, "P5", 25.4, 25.4)
        schematic.add_wire(root, [(25.4, 25.4), (50.8, 25.4)])
        schematic.add_label(root, "SIG", 50.8, 25.4)
        content = Path(root).read_text()
        (net,) = netquery.net_at_point(root, 33.02, 25.4)["nets"]
        assert (net["sheet"], net["net"], refs(net)) == ("/", "/SIG", ["P5"])
        assert Path(root).read_text() == content

    def test_unnamed_wire(self, design):
        root, _ = design
        schematic.add_wire(root, [(25.4, 25.4), (50.8, 25.4)])
        assert netquery.net_at_point(root, 33.02, 25.4) == {
            "nets": [{"sheet": "/", "net": None, "pins": []}]}

    def test_crossing_wires_are_two_nets(self, design):
        root, _ = design
        place(root, "P5", 25.4, 25.4)
        place(root, "P6", 38.1, 12.7)
        schematic.add_wires(root, [[(25.4, 25.4), (50.8, 25.4)], [(38.1, 12.7), (38.1, 38.1)]])
        found = netquery.net_at_point(root, 38.1, 25.4)["nets"]
        assert sorted(refs(n) for n in found) == [["P5"], ["P6"]]
        schematic.add_junction(root, 38.1, 25.4)
        (net,) = netquery.net_at_point(root, 38.1, 25.4)["nets"]
        assert refs(net) == ["P5", "P6"]

    def test_each_use_of_a_sheet(self, design):
        root, sub = design
        place(sub, "P1", 50.8, 50.8)
        place(root, "P5", 101.6, 55.88)
        found = netquery.net_at_point(sub, 50.8, 50.8)["nets"]
        assert [(n["sheet"], refs(n)) for n in found] == [
            ("/left/", ["P1", "P5"]), ("/right/", ["P2"])]

    def test_empty_place(self, design):
        with pytest.raises(ValueError, match="No wire, pin or label"):
            netquery.net_at_point(design[0], 5, 5)

    @needs_symbol_libs
    def test_power_symbol(self, design):
        root, _ = design
        schematic.add_power_symbol(root, "GND", 25.4, 25.4)
        assert netquery.net_at_point(root, 25.4, 25.4)["nets"][0]["net"] == "GND"


class TestUnconnected:
    def test_lists_open_and_lonely_pins(self, design):
        root, sub = design
        place(root, "B1", 50.8, 25.4, BAR_PART)
        place(root, "B2", 50.8, 38.1, BAR_PART)
        place(sub, "B3", 101.6, 101.6, BAR_PART)
        schematic.add_wire(root, [(55.88, 25.4), (55.88, 38.1)])
        schematic.add_no_connect(root, 45.72, 25.4)
        schematic.add_label(root, "ALONE", 45.72, 38.1)
        result = netquery.unconnected_pins(root)
        assert [(p["ref"], p["pin"]) for p in result["unconnected"]] == [
            ("B3", "1"), ("B3", "2"), ("B4", "1"), ("B4", "2")]
        assert result["unconnected"][3] == {
            "ref": "B4", "pin": "2", "function": "Pin_2", "type": "passive",
            "sheet": "/right/", "file": sub, "x": 106.68, "y": 101.6}
        (lonely,) = result["single_pin_nets"]
        assert (lonely["net"], lonely["ref"], lonely["x"]) == ("/ALONE", "B2", 45.72)
        assert netquery.unconnected_pins(root, whole_design=False)["unconnected"] == []


def test_tool_wants_a_pin_or_a_place(design):
    for arguments in ({}, {"reference": "P1"}, {"x": 1.0}, {"reference": "P1", "pin": "1",
                                                            "x": 1.0, "y": 1.0}):
        with pytest.raises(ValueError, match="either reference and pin, or x and y"):
            server.schematic_get_net(design[0], **arguments)
