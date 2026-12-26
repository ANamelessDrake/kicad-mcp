"""Make a small board with real KiCad: python tests/smoke.py. For systems where it's not on the PATH."""

import tempfile
from pathlib import Path

from kicad_mcp import cli, install, libtables, server


def main() -> None:
    print("kicad-cli:", install.find_cli(), libtables.kicad_version())
    print("pcbnew:", cli._find_pcbnew_python())
    print("libraries:", libtables.symbol_dir(), libtables.footprint_dir())
    print("settings:", libtables.config_dir(), "user files:", libtables._user_data_dir())
    # KiCad may run on after a test on Windows, so the folder is left to the system
    folder = Path(tempfile.mkdtemp())
    made = server.project_create(str(folder / "smoke.kicad_pro"), board_width=40, board_height=30)
    sch, board = made["schematic"], made["board"]
    for ref, x in (("R1", 101.6), ("R2", 127.0)):
        server.schematic_place_symbol(sch, "Device:R", ref, "1k", "Resistor_SMD:R_0805_2012Metric", x, 76.2)
        for pin in server.schematic_get_pin_positions(sch, ref)["pins"]:
            server.schematic_add_global_label(sch, f"N{pin['pin_number']}", pin["x"], pin["y"])
    assert server.schematic_run_erc(sch)["count"] == 0
    synced = server.sync_schematic_to_pcb(sch, board)
    assert synced["netlist_source"] == "kicad-cli" and len(synced["added_footprints"]) == 2
    server.pcb_move_footprint(board, "R1", 60, 60)
    server.pcb_move_footprint(board, "R2", 75, 60)
    server.pcb_add_zone(board, "N1", "B.Cu", [[51, 51], [89, 51], [89, 79], [51, 79]])
    print("zones:", server.pcb_fill_zones(board))
    drc = server.pcb_run_drc(board)
    print("DRC:", drc["counts"], drc["parity_checked"], drc["parity_note"])
    assert drc["parity_checked"] and drc["counts"]["by_type"].get("unconnected_items") == 2


if __name__ == "__main__":
    main()
