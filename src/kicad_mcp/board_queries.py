"""Ask KiCad about a board: measurements, connections and placement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import board_read, cli
from .board_items import item_uuid, pick_footprint
from .guard import BOARD, check_path
from .sexp_parser import load_design

_SCRIPT = Path(__file__).with_name("pcbnew_script.py")


def ask_kicad(query: str, file_path: str, timeout: int = 120, **args: Any) -> dict[str, Any]:
    """Run one of the queries in pcbnew_script.py on a board."""
    request = json.dumps({"query": query, "path": str(Path(file_path).absolute()), "args": args})
    output = cli._run_pcbnew(
        f"import runpy; runpy.run_path({str(_SCRIPT)!r})['main']({request!r})", timeout=timeout
    )
    return json.loads(output.rpartition("\nRESULT")[2])


def footprint_details(file_path: str, reference: str) -> dict[str, Any]:
    """Return one footprint with its pads, bounding boxes and courtyards."""
    root = load_design(file_path, BOARD)
    node = pick_footprint(root, reference)
    if node is None:
        raise ValueError(f"No footprint {reference!r} on this board. Use pcb_list_footprints.")
    details = board_read.plain(board_read.read_footprint(node))
    shared = [fp for fp in root.find_all("footprint") if item_uuid(fp) == item_uuid(node)]
    if len(shared) > 1 or not item_uuid(node):
        raise ValueError(
            f"Footprint {reference!r} has no UUID of its own, so KiCad can't be asked about it. "
            "Run pcb_repair_uuids first."
        )
    return details | ask_kicad("footprint", file_path, uuid_wanted=item_uuid(node))


def net_details(file_path: str, net_name: str) -> dict[str, Any]:
    """Return a net's pads, copper and which of its pads are connected."""
    check_path(file_path, BOARD)
    known = [n["name"] for n in board_read.list_nets(file_path)]
    board_read.require_known(net_name, known, "net")
    result = ask_kicad("net", file_path, name=net_name)
    unfilled = [z["uuid"] for z in result["zones"] if not z["filled"]]
    if unfilled:
        result["note"] = (
            f"{len(unfilled)} of this net's zones are not filled, so what they connect is not "
            "counted. Run pcb_fill_zones first."
        )
    return {"net": net_name, **result}


def statistics(file_path: str) -> dict[str, Any]:
    """Return counts, sizes and lengths for a whole board."""
    check_path(file_path, BOARD)
    return ask_kicad("statistics", file_path)


def check_placement(file_path: str) -> dict[str, Any]:
    """Return overlapping courtyards, parts beyond the outline and missing courtyards."""
    check_path(file_path, BOARD)
    result = ask_kicad("placement", file_path)
    result["ok"] = not (result["overlaps"] or result["outside"]) and result["outline"] == "ok"
    return result
