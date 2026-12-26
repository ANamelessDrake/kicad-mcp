"""MCP server entry point — registers all KiCad tools.

Run with: python -m kicad_mcp.server
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from dataclasses import asdict
from pathlib import Path

from mcp.server.fastmcp import Image

from . import (
    autowire, board_edit, board_queries, board_read, board_repair, bom, checks, cli, fab, jlcpcb,
    libinfo, library, libtables, netlist, netquery, newproject, pcb, project, render, routing,
    schematic, sheet_items, sheets, sync,
)
from .threaded_mcp import ThreadedFastMCP


def _configure_logging() -> logging.Logger:
    _logger = logging.getLogger("kicad_mcp")
    level_str = os.environ.get("KICAD_MCP_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_str, logging.INFO)
    _logger.setLevel(level)

    # Log to stderr — MCP uses stdout for JSON-RPC protocol
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    ))
    _logger.addHandler(stderr_handler)
    # Don't also emit through the root logger (FastMCP configures one)
    _logger.propagate = False

    # Optional file logging
    log_file = os.environ.get("KICAD_MCP_LOG_FILE")
    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        ))
        _logger.addHandler(file_handler)

    return _logger


logger = _configure_logging()

mcp = ThreadedFastMCP(
    "kicad",
    instructions=(
        "Schematic and PCB design tools for KiCad 8, 9 and 10. Edits to one file run one at a time, "
        "also across servers; a call fails without changing anything if the file stays "
        "busy for 30 s. A \"warning\" in an edit's result means the file is open in "
        "KiCad: tell the user to reload it there (File > Revert) before saving, or "
        "KiCad will overwrite the edit."
    ),
)


# ── Schematic Tools ─────────────────────────────────────────────────────────


@mcp.tool()
def schematic_read(file_path: str) -> dict:
    """Read and parse a .kicad_sch file.

    Returns {symbols, wires, labels, junctions, no_connects, buses, bus_entries,
    sheets, texts, paper, title_block}; positions are in mm. Each symbol has its
    reference, value, footprint, position, pins and the dnp, in_bom and on_board
    flags. labels holds local, global and hierarchical ones (label_type). A sheet
    has its file, pins and page numbers.

    A file that the design uses as a sheet more than once has one reference per
    use: "references" maps each sheet to it, and "reference" is the first.
    """
    logger.info("schematic_read: %s", file_path)
    data = schematic.read_schematic(file_path)
    return asdict(data)


@mcp.tool()
def schematic_place_symbol(
    file_path: str,
    lib_id: str,
    reference: str,
    value: str,
    footprint: str,
    x: float,
    y: float,
    rotation: float = 0,
    unit: int = 1,
    mirror: str | None = None,
) -> dict:
    """Place a component symbol in the schematic.

    Args:
        file_path: Path to the .kicad_sch file (created if it doesn't exist).
        lib_id: KiCad library symbol ID (e.g., "Device:R", "Device:C").
        reference: Reference designator (e.g., "R1", "C1").
        value: Component value (e.g., "10K", "100nF").
        footprint: Footprint library ID (e.g., "Resistor_SMD:R_0603_1608Metric").
        x: X position in mm (snapped to the 1.27 mm grid).
        y: Y position in mm (snapped to the 1.27 mm grid).
        rotation: Counterclockwise rotation, a multiple of 90 degrees (default 0).
        unit: Unit to place for multi-unit parts (e.g. 2 for the second op-amp
              of an LM358). Place each unit with the same reference.
        mirror: "x" to flip it top to bottom or "y" left to right, after the
              rotation (default: not mirrored).

    Pins that land on a wire are connected to it. In a sheet that the design
    uses more than once, the reference goes to the first use and each other use
    gets the next free number.

    Fails if the symbol isn't in the schematic or KiCad's libraries, or if the
    same reference and unit are already placed on any sheet of the design (found
    through the .kicad_pro in the file's folder or the two above it).

    Returns {uuid}, plus "references" ({sheet: reference}) in a reused sheet and
    "junctions_added" if a pin landed on a wire.
    """
    logger.info("schematic_place_symbol: %s %s at (%s,%s)", lib_id, reference, x, y)
    result = schematic.place_symbols(file_path, [{
        "lib_id": lib_id, "reference": reference, "value": value, "footprint": footprint,
        "x": x, "y": y, "rotation": rotation, "unit": unit, "mirror": mirror,
    }])
    uuid = result.pop("uuids")[0]
    if "references" in result:
        result["references"] = result["references"][uuid]
    return {"uuid": uuid, **result}


@mcp.tool()
def schematic_place_symbols(file_path: str, symbols: list[dict]) -> dict:
    """Place several component symbols in one operation (one file read/write cycle).

    Args:
        file_path: Path to the .kicad_sch file (created if it doesn't exist).
        symbols: List of dicts with lib_id, reference, x and y, and optionally
            value (default: the library's), footprint, rotation, unit and mirror,
            as for schematic_place_symbol. Positions snap to the 1.27 mm grid.

    Places nothing if any of them fails, for the reasons schematic_place_symbol
    gives.

    Returns {uuids}, plus "references" ({uuid: {sheet: reference}}) in a sheet the
    design uses more than once, and "junctions_added" if pins landed on wires.
    """
    logger.info("schematic_place_symbols: %d symbols", len(symbols))
    return schematic.place_symbols(file_path, symbols)


@mcp.tool()
def schematic_add_wire(
    file_path: str, points: list[list[float]], snap: bool = True
) -> dict:
    """Add a wire between a series of (x, y) points.

    Where the wire ends on another wire, or runs over a pin or another wire's
    end, they are connected as in KiCad's editor: the wire is split there, with a
    junction dot if three or more things meet. Wires that only cross are not
    connected; use schematic_add_junction for that.

    Args:
        file_path: Path to the .kicad_sch file.
        points: List of [x, y] coordinate pairs in mm.
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns {uuid: last segment, uuids: all segments, pins: every pin that lies
    on the wire}, plus "junctions_added" and "open_ends" (ends of the wire that
    touch nothing) if there are any. Check pins for ones you did not mean to
    connect.
    """
    result = schematic.add_wires(file_path, [points], snap)
    uuids = result.pop("wires")[0]
    return {"uuid": uuids[-1], "uuids": uuids, **result}


@mcp.tool()
def schematic_add_wires(
    file_path: str, wires: list[list[list[float]]], snap: bool = True
) -> dict:
    """Add several wires in one operation (one file read/write cycle).

    They connect to each other and to what is there as in schematic_add_wire.

    Args:
        file_path: Path to the .kicad_sch file.
        wires: One list of [x, y] points in mm per wire.
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns {wires: [segment uuids of each], pins: every pin that lies on them},
    plus "junctions_added" and "open_ends" if there are any.
    """
    logger.info("schematic_add_wires: %d wires", len(wires))
    return schematic.add_wires(file_path, wires, snap)


@mcp.tool()
def schematic_move_wire(
    file_path: str, uuid: str, points: list[list[float]], snap: bool = True
) -> dict:
    """Redraw one wire segment along new points.

    Only that segment changes: wires and pins attached to its old ends stay
    where they are. It connects at the new place as in schematic_add_wire.

    Args:
        file_path: Path to the .kicad_sch file.
        uuid: UUID of the segment (see schematic_read).
        points: New [x, y] points in mm, two or more.
        snap: Snap coordinates to the 1.27 mm grid (default true).

    Returns {moved}, false if there is no such wire, with uuids, pins (every pin
    on the new wire) and, if there are any, "open_ends" (wire ends that touch
    nothing, at the old or new place), "junctions_added" and "junctions_removed".
    """
    return sheet_items.move_wire(file_path, uuid, points, snap)


@mcp.tool()
def schematic_connect_pins(
    file_path: str, ref1: str, pin1: str, ref2: str, pin2: str
) -> dict:
    """Draw a wire between two pins that touches no other pin, wire end or label.

    Finds a path of horizontal and vertical parts around symbols and sheets. It
    may cross other wires, which does not connect to them. To join a pin to a net
    that already has a wire, use schematic_add_wire or a label.

    Args:
        file_path: Path to the .kicad_sch file.
        ref1: Reference of the first symbol, on this sheet.
        pin1: Its pin number, or pin name if only one pin has it.
        ref2: Reference of the second symbol.
        pin2: Its pin number or name.

    Returns {connected: true, points, uuids}, both empty if wires already join the
    pins. If there is no clear path nothing is
    drawn and it returns {connected: false, reason, suggested_labels: [{x, y,
    rotation}]}: put a label of the same name at both with schematic_add_labels.
    """
    return autowire.connect_pins(file_path, ref1, pin1, ref2, pin2)


@mcp.tool()
def schematic_get_net(
    file_path: str, reference: str | None = None, pin: str | None = None,
    x: float | None = None, y: float | None = None,
) -> dict:
    """Find which net a pin or a position is on, and the net's other pins.

    The answer comes from kicad-cli's netlist of the whole design, so it follows
    labels, power symbols and sheet pins. Give reference and pin, or x and y.

    Args:
        file_path: Path to the .kicad_sch file.
        reference: Reference of a symbol on this sheet.
        pin: Its pin number, or pin name if only one pin has it.
        x: X position in mm of a point on a wire, pin or label (not snapped).
        y: Y position in mm.

    Returns {net, pins: [{ref, pin, function}]} for a pin; net is null if it is not
    connected. For a position returns {nets: [{sheet, net, pins}]}: one per wire
    where wires cross unconnected, and one per use of a reused sheet. Power symbols
    are not listed as pins. Fails if nothing is at the position.
    """
    if (reference is None) != (pin is None) or (x is None) != (y is None) or (
        (reference is None) == (x is None)
    ):
        raise ValueError("Give either reference and pin, or x and y.")
    if reference is not None:
        return netquery.net_of_pin(file_path, reference, pin)
    return netquery.net_at_point(file_path, x, y)


@mcp.tool()
def schematic_unconnected_pins(file_path: str, whole_design: bool = True) -> dict:
    """List pins that connect to nothing, from kicad-cli's netlist.

    Args:
        file_path: Path to the .kicad_sch file.
        whole_design: Include the design's other sheets (default true); false for
            this file only.

    Returns {unconnected: [{ref, pin, function, type, sheet, file, x, y}],
    single_pin_nets: [...]}. single_pin_nets are pins alone on a net that has a
    name, such as a label used only once; they also have "net". Pins with a
    no-connect flag are left out.
    """
    return netquery.unconnected_pins(file_path, whole_design)


@mcp.tool()
def schematic_add_junction(file_path: str, x: float, y: float, snap: bool = True) -> dict:
    """Connect all wires that meet or cross at a point, with a junction dot.

    Only needed to join wires that cross: schematic_add_wire adds the junctions
    where wires meet. To disconnect them again, delete the junction.

    Args:
        file_path: Path to the .kicad_sch file.
        x: X position in mm.
        y: Y position in mm.
        snap: Snap coordinates to the 1.27 mm grid (default true).

    Returns {uuid, created}; created is false if there already was a junction.
    Fails if there are not at least two wires or pins at the point.
    """
    return schematic.add_junction(file_path, x, y, snap)


@mcp.tool()
def schematic_add_missing_junctions(file_path: str) -> dict:
    """Connect every wire end or pin that lies on the middle of a wire.

    Repairs a schematic whose wires were drawn without junctions: KiCad treats
    a wire that ends on the middle of another as not connected. Wires that only
    cross are left alone. This can change nets, so compare the netlist after.

    Args:
        file_path: Path to the .kicad_sch file.

    Returns {junctions_added: [{x, y}], wires_split: count}.
    """
    return schematic.add_missing_junctions(file_path)


@mcp.tool()
def schematic_add_label(
    file_path: str, name: str, x: float, y: float, rotation: float = 0, snap: bool = True
) -> dict:
    """Add a net label at a position in the schematic.

    Args:
        file_path: Path to the .kicad_sch file.
        name: Net name (e.g., "3V3", "SDA").
        x: X position in mm.
        y: Y position in mm.
        rotation: Rotation, a multiple of 90 degrees (default 0).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns the UUID of the label.
    """
    uuid = schematic.add_label(file_path, name, x, y, rotation, snap)
    return {"uuid": uuid}


@mcp.tool()
def schematic_add_power_symbol(
    file_path: str, name: str, x: float, y: float, rotation: float = 0, snap: bool = True
) -> dict:
    """Add a power port symbol (GND, +3V3, +5V, etc.) at a position.

    Args:
        file_path: Path to the .kicad_sch file.
        name: Symbol name in KiCad's power library (e.g., "GND", "+3V3", "+5V").
        x: X position in mm.
        y: Y position in mm.
        rotation: Rotation, a multiple of 90 degrees (default 0).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns the UUID of the power symbol.
    """
    uuid = schematic.add_power_symbol(file_path, name, x, y, rotation, snap)
    return {"uuid": uuid}


@mcp.tool()
def schematic_add_global_label(
    file_path: str,
    name: str,
    x: float,
    y: float,
    rotation: float = 0,
    snap: bool = True,
    shape: str = "input",
) -> dict:
    """Add a global label for inter-sheet connectivity.

    Args:
        file_path: Path to the .kicad_sch file.
        name: Global label name.
        x: X position in mm.
        y: Y position in mm.
        rotation: Rotation, a multiple of 90 degrees (default 0).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.
        shape: input, output, bidirectional, tri_state or passive (default input).

    Returns the UUID of the global label.
    """
    uuid = schematic.add_global_label(file_path, name, x, y, rotation, snap, shape)
    return {"uuid": uuid}


@mcp.tool()
def schematic_add_hierarchical_label(
    file_path: str, name: str, x: float, y: float, rotation: float = 0,
    shape: str = "input", snap: bool = True,
) -> dict:
    """Add a hierarchical label: connects a net to the sheet pin of that name.

    The parent sheet needs a pin with the same name; see schematic_add_sheet_pins.

    Args:
        file_path: Path to the .kicad_sch file of the sub-sheet.
        name: Label text, the same as the sheet pin's name.
        x: X position in mm.
        y: Y position in mm.
        rotation: Direction the text extends from the point: 0 right, 90 up,
            180 left, 270 down.
        shape: "input", "output", "bidirectional", "tri_state" or "passive".
        snap: Snap coordinates to the 1.27 mm grid (default true).

    Returns the UUID of the label.
    """
    uuid = sheet_items.add_hierarchical_label(file_path, name, x, y, rotation, shape, snap)
    return {"uuid": uuid}


@mcp.tool()
def schematic_move_label(
    file_path: str, uuid: str, x: float | None = None, y: float | None = None,
    rotation: float | None = None, snap: bool = True,
) -> dict:
    """Move and/or rotate a local, global or hierarchical label.

    Args:
        file_path: Path to the .kicad_sch file.
        uuid: UUID of the label (see schematic_read).
        x: New X position in mm (default: keep).
        y: New Y position in mm (default: keep).
        rotation: Direction the text extends from the point: 0 right, 90 up,
            180 left, 270 down (default: keep).
        snap: Snap x and y to the 1.27 mm grid (default true).

    Returns {moved}, false if there is no such label, plus "open_ends" if the end
    of a wire now touches nothing at the old position.
    """
    return sheet_items.move_label(file_path, uuid, x, y, rotation, snap)


@mcp.tool()
def schematic_add_sheet(
    file_path: str, name: str, sheet_file: str, x: float, y: float,
    width: float = 25.4, height: float | None = None, pins: list[dict] | None = None,
) -> dict:
    """Add a sheet symbol for another schematic file, creating that file if needed.

    Use the same sheet_file again to reuse a circuit: parts in it get separate
    references for each use.

    Args:
        file_path: Path to the parent .kicad_sch file.
        name: Sheet name, unique in the parent.
        sheet_file: The sub-sheet's .kicad_sch, relative to the parent's folder.
        x: X position in mm of the top left corner (snapped to 1.27 mm).
        y: Y position in mm of the top left corner (snapped to 1.27 mm).
        width: Width in mm (default 25.4).
        height: Height in mm (default: what the pins need, at least 12.7).
        pins: List of dicts with name and optionally shape ("input", default,
            "output", "bidirectional", "tri_state", "passive"), side ("left",
            default, "right", "top", "bottom") and offset (mm from the top or left
            corner; default the next free place). If omitted, one pin for each
            hierarchical label of an existing file, inputs left and others right.

    A file created here gets a hierarchical label for each pin. Fails if the sheet
    would contain itself.

    Returns {uuid, file, created_file, pins: [{name, uuid, x, y}]}, plus, if there
    are any, "references" ({prefix: [new references]} given to parts already in the
    file), "pins_without_label", "labels_without_pin" and "junctions_added".
    """
    logger.info("schematic_add_sheet: %s (%s)", name, sheet_file)
    return sheets.add_sheet(file_path, name, sheet_file, x, y, width, height, pins)


@mcp.tool()
def schematic_add_sheet_pins(
    file_path: str, sheet: str, pins: list[dict] | None = None
) -> dict:
    """Add pins to a sheet symbol, to connect to the hierarchical labels inside it.

    Args:
        file_path: Path to the .kicad_sch file that holds the sheet symbol.
        sheet: The sheet's name or UUID.
        pins: As for schematic_add_sheet. If omitted, one for every hierarchical
            label in the sheet's file that has no pin yet.

    Returns {pins: [{name, uuid, x, y}]}, plus "pins_without_label" and
    "labels_without_pin" if the two don't match.
    """
    return sheets.add_sheet_pins(file_path, sheet, pins)


@mcp.tool()
def schematic_add_text(
    file_path: str, text: str, x: float, y: float, rotation: float = 0, size: float = 1.27
) -> dict:
    """Add a text note to the schematic. It has no electrical meaning.

    Args:
        file_path: Path to the .kicad_sch file.
        text: The text; may have several lines.
        x: X position in mm of the text's bottom left corner.
        y: Y position in mm of the text's bottom left corner.
        rotation: Counterclockwise rotation, a multiple of 90 degrees (default 0).
        size: Text height in mm (default 1.27).

    Returns the UUID of the text.
    """
    return {"uuid": sheet_items.add_text(file_path, text, x, y, rotation, size)}


@mcp.tool()
def schematic_set_title_block(
    file_path: str, title: str | None = None, date: str | None = None, rev: str | None = None,
    company: str | None = None, comments: dict[str, str] | None = None,
) -> dict:
    """Change the title block of one sheet. Each schematic file has its own.

    Args:
        file_path: Path to the .kicad_sch file.
        title: Title. As for every field: omit to keep it, "" to remove it.
        date: Date, as text.
        rev: Revision.
        company: Company.
        comments: Comment number, "1" to "9", to text.

    Returns {title_block} with every field now set.
    """
    return {"title_block": sheet_items.set_title_block(
        file_path, title, date, rev, company, comments)}


@mcp.tool()
def schematic_set_symbol_flags(
    file_path: str, reference: str, dnp: bool | None = None, in_bom: bool | None = None,
    on_board: bool | None = None, exclude_from_sim: bool | None = None,
) -> dict:
    """Set whether a part is fitted, in the BOM, on the board and simulated.

    Applies to all units of the part, on other sheets too.

    Args:
        file_path: Path to the .kicad_sch file.
        reference: Reference designator (e.g., "R1").
        dnp: True for "do not populate".
        in_bom: False to leave it out of the bill of materials.
        on_board: False to leave it out of the board.
        exclude_from_sim: True to leave it out of simulation.

    Omitted flags stay as they are.

    Returns {updated, units} or {updated: false, error}, plus "files" if other
    sheets changed, and "also_affects" with the references of the same symbol in
    other uses of a reused sheet: they share its flags.
    """
    return schematic.set_part_flags(
        file_path, reference, dnp=dnp, in_bom=in_bom, on_board=on_board,
        exclude_from_sim=exclude_from_sim)


@mcp.tool()
def schematic_delete(file_path: str, uuid: str) -> dict:
    """Delete any schematic element by UUID.

    A junction that no longer joins three things goes too, and the wire it had split
    becomes one again (under one of the two UUIDs). Deleting a junction disconnects
    the wires that cross or end there. A wire drawn with several segments, or split by a
    junction, has a UUID per segment.

    Args:
        file_path: Path to the .kicad_sch file.
        uuid: UUID of the element to delete.

    Returns {deleted}, plus "open_ends" ([{x, y}], wire ends that now touch
    nothing) and "junctions_removed" if there are any.
    """
    result = schematic.delete_items(file_path, [uuid])
    return {"deleted": result.pop("found")[0], **result}


@mcp.tool()
def schematic_add_labels(file_path: str, labels: list[dict], snap: bool = True) -> dict:
    """Add multiple net labels in a single operation (one file read/write cycle).

    Args:
        file_path: Path to the .kicad_sch file.
        labels: List of label dicts, each with keys: name (str), x (float), y (float),
                and optionally rotation (a multiple of 90 degrees, default 0).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns JSON with list of UUIDs.
    """
    logger.info("schematic_add_labels: %d labels", len(labels))
    uuids = schematic.add_labels_batch(file_path, labels, snap)
    return {"uuids": uuids, "count": len(uuids)}


@mcp.tool()
def schematic_delete_many(file_path: str, uuids: list[str]) -> dict:
    """Delete multiple schematic elements by UUID in a single operation.

    A junction that no longer joins three things goes too, and the wire it had split
    becomes one again (under one of the two UUIDs). Deleting a junction disconnects
    the wires that cross or end there. A wire drawn with several segments, or split by a
    junction, has a UUID per segment.

    Args:
        file_path: Path to the .kicad_sch file.
        uuids: List of UUIDs to delete.

    Returns {results: [whether each was found and deleted], deleted_count}, plus
    "open_ends" ([{x, y}], wire ends that now touch nothing) and
    "junctions_removed" if there are any.
    """
    logger.info("schematic_delete_many: %d uuids", len(uuids))
    result = schematic.delete_items(file_path, uuids)
    found = result.pop("found")
    return {"results": found, "deleted_count": sum(found), **result}


@mcp.tool()
def schematic_add_power_symbols(
    file_path: str, symbols: list[dict], snap: bool = True
) -> dict:
    """Add multiple power symbols in a single operation (one file read/write cycle).

    Args:
        file_path: Path to the .kicad_sch file.
        symbols: List of dicts, each with keys: name (str, e.g. "GND", "+3V3"),
                 x (float), y (float), and optionally rotation (a multiple of
                 90 degrees, default 0).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns JSON with list of UUIDs.
    """
    logger.info("schematic_add_power_symbols: %d symbols", len(symbols))
    uuids = schematic.add_power_symbols_batch(file_path, symbols, snap)
    return {"uuids": uuids, "count": len(uuids)}


@mcp.tool()
def schematic_get_pin_positions(
    file_path: str, reference: str, unit: int | None = None
) -> dict:
    """Get the actual pin endpoint positions for a component in schematic coordinates.

    Reads the component's position, rotation and mirroring, looks up pin
    offsets from the lib_symbols definition, and applies the same transform
    KiCad does. Use this to find the exact coordinates where labels and wires
    should connect to a component.

    Args:
        file_path: Path to the .kicad_sch file.
        reference: Reference designator (e.g., "R1", "U1", "J1").
        unit: For multi-unit parts, only this unit (default: all placed units).

    Returns JSON list of {pin_number, pin_name, unit, x, y} for each pin;
    pin_name is "" for an unnamed pin.
    """
    logger.info("schematic_get_pin_positions: %s in %s", reference, file_path)
    pins = schematic.get_pin_positions(file_path, reference, unit)
    return {"pins": pins, "count": len(pins)}


@mcp.tool()
def schematic_add_no_connect(
    file_path: str, x: float, y: float, snap: bool = True
) -> dict:
    """Add a no-connect (X) flag at a pin position.

    Args:
        file_path: Path to the .kicad_sch file.
        x: X position in mm.
        y: Y position in mm.
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns the UUID of the no-connect flag.
    """
    uuid = schematic.add_no_connect(file_path, x, y, snap)
    return {"uuid": uuid}


@mcp.tool()
def schematic_add_no_connects(
    file_path: str, positions: list[dict], snap: bool = True
) -> dict:
    """Add multiple no-connect flags in a single operation.

    Args:
        file_path: Path to the .kicad_sch file.
        positions: List of dicts with keys: x (float), y (float).
        snap: Snap coordinates to the 1.27 mm grid (default true). Pass false
              when targeting off-grid pins reported by schematic_get_pin_positions.

    Returns JSON with list of UUIDs.
    """
    logger.info("schematic_add_no_connects: %d positions", len(positions))
    uuids = schematic.add_no_connects_batch(file_path, positions, snap)
    return {"uuids": uuids, "count": len(uuids)}


@mcp.tool()
def schematic_modify_lib_symbol_pin(
    file_path: str, lib_id: str, pin_number: str, pin_type: str
) -> dict:
    """Modify a pin's electrical type in the schematic's lib_symbols section.

    Use this to fix ERC conflicts by changing a pin's type (e.g., changing an
    output pin to passive to resolve a conflict with another output).

    Args:
        file_path: Path to the .kicad_sch file.
        lib_id: Library symbol ID (e.g., "Interface_Optical:TSOP382xx").
        pin_number: Pin number to modify (e.g., "1").
        pin_type: New electrical type. Valid values: input, output, bidirectional,
                  tri_state, passive, free, unspecified, power_in, power_out,
                  open_collector, open_emitter, no_connect.

    Returns whether the pin was found and modified; an invalid pin_type is an error.
    """
    logger.info("schematic_modify_lib_symbol_pin: %s pin %s -> %s", lib_id, pin_number, pin_type)
    ok = schematic.modify_lib_symbol_pin(file_path, lib_id, pin_number, pin_type)
    return {"modified": ok}


@mcp.tool()
def schematic_annotate(file_path: str, whole_design: bool = False) -> dict:
    """Assign reference designators to unannotated symbols.

    Finds all symbols with '?' in their reference (e.g., R?, C?, U?), and assigns
    the lowest numbers per prefix that no sheet of the design uses. Units of a
    multi-unit part (same lib_id and value) share one designator, like KiCad.
    A sheet that is used more than once gets separate numbers for each use;
    parts that lack one of them, and so show up twice under one reference, are
    fixed too.

    Args:
        file_path: Path to the .kicad_sch file.
        whole_design: Annotate every sheet of the design instead of only this
            file (default false).

    Returns {"changes": {"R": ["R1", "R2"], "C": ["C1"]}}, plus "files" with the
    files written if other sheets changed.
    """
    logger.info("schematic_annotate: %s", file_path)
    return schematic.annotate(file_path, whole_design)


@mcp.tool()
def schematic_move_symbol(
    file_path: str,
    reference: str,
    x: float,
    y: float,
    rotation: float | None = None,
    unit: int | None = None,
    mirror: str | None = None,
) -> dict:
    """Move an existing schematic symbol to a new position.

    Args:
        file_path: Path to the .kicad_sch file.
        reference: Reference designator (e.g., "U1", "R1").
        x: New X position in mm (snapped to 1.27mm grid).
        y: New Y position in mm (snapped to 1.27mm grid).
        rotation: New rotation, a multiple of 90 degrees (optional, keeps the
            current one if not specified).
        unit: Which unit to move, required when a multi-unit part has several
              placed units.
        mirror: "x" to flip it top to bottom, "y" left to right, after the
              rotation, or "none" (default: keep as it is).

    The symbol's fields (reference, value text) move and turn with it. Wires and
    labels do not: redraw or delete the ones left behind. Pins that land on a
    wire are connected to it.

    Returns {moved}, false if there is no such symbol, plus, if there are any,
    "disconnected_pins" ([{pin, x, y}], pins that were attached to something at
    that old position), "open_ends" (wire ends now touching nothing),
    "junctions_added" and "junctions_removed".
    """
    return schematic.relocate_symbol(file_path, reference, x, y, rotation, unit, mirror)


@mcp.tool()
def schematic_add_lib_symbol(
    file_path: str,
    lib_id: str,
    pins: list[dict],
    rectangle: dict | None = None,
    properties: dict | None = None,
) -> dict:
    """Add a custom symbol definition to the schematic's lib_symbols section.

    Use this for components not in KiCad's standard libraries. After adding,
    use schematic_place_symbol to place instances referencing the same lib_id.

    Args:
        file_path: Path to the .kicad_sch file (created if it doesn't exist).
        lib_id: Library ID (e.g., "RF:CC1101").
        pins: List of pin dicts, each with:
              - number (str): Pin number
              - name (str): Pin name
              - type (str): Electrical type: input, output, bidirectional, tri_state,
                passive, free, unspecified, power_in, power_out, open_collector,
                open_emitter or no_connect
              - x (float): X position relative to symbol center
              - y (float): Y position relative to symbol center
              - rotation (float): Pin rotation in degrees (0=right, 90=up, 180=left, 270=down)
        rectangle: Optional body rectangle {x1, y1, x2, y2} for the symbol outline.
        properties: Optional dict of property name -> value (Reference, Value, Footprint, etc.).

    Returns {added: true}, or {added: false} if the lib_id already exists.
    Invalid pin definitions are an error.
    """
    logger.info("schematic_add_lib_symbol: %s with %d pins", lib_id, len(pins))
    ok = schematic.add_lib_symbol(file_path, lib_id, pins, rectangle, properties)
    return {"added": ok}


@mcp.tool()
def schematic_delete_lib_symbol(file_path: str, lib_id: str) -> dict:
    """Delete an unused symbol definition from the schematic's lib_symbols section.

    Refuses to delete if any symbol instances still reference it.

    Args:
        file_path: Path to the .kicad_sch file.
        lib_id: Library ID to delete (e.g., "Connector_Generic:Conn_01x08").

    Returns {deleted: true, lib_id} or {deleted: false, reason}.
    """
    result = schematic.delete_lib_symbol(file_path, lib_id)
    return result


@mcp.tool()
def schematic_cleanup_lib_symbols(file_path: str) -> dict:
    """Remove all orphaned lib_symbol definitions with no matching instances.

    Finds lib_symbols that are defined but not referenced by any placed symbol,
    and removes them. Useful after deleting components to clean up phantom ERC errors.

    Args:
        file_path: Path to the .kicad_sch file.

    Returns JSON with list of removed lib_ids.
    """
    logger.info("schematic_cleanup_lib_symbols: %s", file_path)
    removed = schematic.cleanup_lib_symbols(file_path)
    return {"removed": removed, "count": len(removed)}


@mcp.tool()
def schematic_set_symbol_property(
    file_path: str,
    reference: str,
    property_name: str,
    value: str,
    unit: int | None = None,
) -> dict:
    """Set a property on a placed symbol instance without disturbing pins/wires.

    Looks up the symbol by reference and replaces the named property's value.
    Preserves the property's position and effects. Creates the property if it
    doesn't exist (hidden by default).

    Changing "Reference" renames all units of the part, on other sheets too, and
    fails if any sheet of the design uses the new one. In a sheet that is used
    more than once, only the use that has this reference is renamed; all other
    properties are shared by every use.

    Args:
        file_path: Path to the .kicad_sch file.
        reference: Reference designator (e.g., "U4", "R1").
        property_name: "Footprint", "Value", "Reference", "Datasheet",
                       "Description", or any custom field.
        value: New value.
        unit: For multi-unit symbols, change only this unit. By default the change
              applies to all placed units; Reference always applies to all units.

    Returns {updated, old_value, units} or {updated: false, error, [units]}, plus
    "files" with the files written if a rename changed other sheets.
    """
    logger.info("schematic_set_symbol_property: %s.%s = %r", reference, property_name, value)
    result = schematic.set_symbol_property(file_path, reference, property_name, value, unit)
    return result


@mcp.tool()
def schematic_set_lib_symbol_property(
    file_path: str,
    lib_id: str,
    property_name: str,
    value: str,
) -> dict:
    """Set a property on a lib_symbol definition (the default for new instances).

    Args:
        file_path: Path to the .kicad_sch file.
        lib_id: Library symbol ID (e.g., "Custom:AM32_ESC").
        property_name: Property name to set.
        value: New value.

    Returns {updated, old_value} or {updated: false, error}.
    """
    logger.info("schematic_set_lib_symbol_property: %s.%s = %r", lib_id, property_name, value)
    result = schematic.set_lib_symbol_property(file_path, lib_id, property_name, value)
    return result


@mcp.tool()
def schematic_list_symbols(file_path: str) -> dict:
    """Return a thin listing of all placed symbols (no pin details).

    Cheaper than schematic_read when you only need {reference, value, lib_id,
    footprint, x, y, rotation, unit, uuid} per symbol.

    Args:
        file_path: Path to the .kicad_sch file.

    Returns JSON list of symbol summaries.
    """
    symbols = schematic.list_symbols(file_path)
    return {"symbols": symbols, "count": len(symbols)}


@mcp.tool()
def schematic_rename_label(file_path: str, old_name: str, new_name: str) -> dict:
    """Rename all labels matching old_name to new_name, preserving UUIDs.

    Affects local, global and hierarchical labels and sheet pins in the file. A
    sheet pin and the hierarchical label inside the sheet stay in step: the
    other file is changed too, so the sheets stay connected.

    Args:
        file_path: Path to the .kicad_sch file.
        old_name: Current label text to match.
        new_name: New label text.

    Returns {renamed: int} with the count of labels and pins renamed, plus
    "files" with the files written if others changed too, and
    "global_label_remains_in" with other sheets that still have a global label
    with the old name, which this file no longer connects to.
    """
    logger.info("schematic_rename_label: %r -> %r", old_name, new_name)
    result = schematic.rename_label(file_path, old_name, new_name)
    return result


@mcp.tool()
def schematic_run_erc(
    file_path: str,
    severity: str | None = None,
    types: list[str] | None = None,
    limit: int = 100,
    timeout: int = cli.CHECK_TIMEOUT,
) -> dict:
    """Run Electrical Rules Check (ERC) on a schematic using kicad-cli.

    Checks the whole hierarchy below file_path, so pass the root sheet.

    Args:
        file_path: Path to the .kicad_sch file.
        severity: Only return "error", "warning" or "exclusion" (violations
            the user excluded in KiCad). Default: all.
        types: Only return these violation types, e.g. ["pin_not_connected"].
        limit: Return at most this many, errors first (default 100, 0 = all).
        timeout: Max seconds (default 600).

    Returns {violations, count, matching, returned, truncated, counts}:
    - violations: [{severity, message, location, type, category, sheet, items}];
      items: [{description, uuid, location}] are the objects involved, and the
      top-level location is that of the first. Locations are {x, y} in mm, on
      the sheet given by the sheet path ("/" is the root).
    - count: all violations; matching: those that pass the filters.
    - truncated: true if limit cut the list short.
    - counts: {by_severity, by_type, by_category} over all violations,
      whatever the filters and limit.

    Fails if the schematic can't be loaded. Requires KiCad.
    """
    logger.info("schematic_run_erc: %s", file_path)
    return checks.summarize(cli.run_erc(file_path, timeout), severity, types, limit=limit)


@mcp.tool()
def schematic_export_image(
    file_path: str,
    output_dir: str,
    format: str = "png",
    dpi: int = 200,
    pages: list[int] | None = None,
    region: list[float] | None = None,
    max_images: int = 4,
):
    """Draw a schematic's sheets as images: files on disk, plus images to look at.

    Args:
        file_path: Path to the .kicad_sch file (the root sheet for a hierarchy).
        output_dir: Directory for the files, one per sheet, named after it.
        format: "png" (default; needs rsvg-convert, ImageMagick or Inkscape) or "svg".
        dpi: Resolution of PNG files, 10-2400 (default 200). Lowered if needed
            to stay within 8000 pixels a side and 16 megapixels.
        pages: Page numbers to export, 1 = root sheet (default: all sheets).
        region: Only show [x1, y1, x2, y2] in mm, in schematic coordinates; use
            it with pages to zoom in on small text.
        max_images: How many sheets to also return as images (default 4,
            0 = none). They are about 1568 pixels wide, independent of dpi.

    Returns {sheets: [{page, output_path, region_mm, dpi, width_px, height_px}],
    page_count, previews} followed by the images, in the order of sheets.
    """
    logger.info("schematic_export_image: %s", file_path)
    info, images = render.schematic_images(
        file_path, output_dir, format, dpi, pages, region, max_images)
    return [info, *(Image(data=png, format="png") for png in images)]


@mcp.tool()
def schematic_export_pdf(file_path: str, output_path: str) -> dict:
    """Export a schematic as a PDF with one page per sheet.

    Args:
        file_path: Path to the .kicad_sch file (the root sheet for a hierarchy).
        output_path: Output PDF file path.

    Returns {output_path}.
    """
    logger.info("schematic_export_pdf: %s", file_path)
    return render.schematic_pdf(file_path, output_path)


@mcp.tool()
def schematic_export_bom(
    file_path: str, output_path: str, format: str = "generic", include_dnp: bool = False,
) -> dict:
    """Export a bill of materials (CSV) from a schematic, all sheets included.

    Parts with the same value, footprint and part numbers share a line. Symbols
    excluded from the BOM are left out, and DNP symbols too unless include_dnp.
    LCSC numbers (C12345) come from symbol fields named LCSC, LCSC Part Number,
    JLCPCB Part # and similar; manufacturer part numbers from MPN,
    Manufacturer Part Number and similar.

    Args:
        file_path: Path to the .kicad_sch file (the root sheet for a hierarchy).
        output_path: Output CSV file path.
        format: "generic" (default; Reference, Quantity, Value, Footprint, LCSC
            Part Number, Manufacturer, Manufacturer Part Number, DNP), "jlcpcb"
            or "pcbway" (the fab's columns). All can be passed to
            pcb_export_manufacturing as bom_path.
        include_dnp: List DNP parts, marked in the DNP column. "generic" only.

    Returns {output_path, bom_lines, bom_missing_lcsc}; bom_missing_lcsc has the
    designators of each line without a part number.
    """
    logger.info("schematic_export_bom: %s format=%s", file_path, format)
    if format != "generic" and format not in bom.FAB_FORMATS:
        raise ValueError(f"Unknown format {format!r}; use 'generic', 'jlcpcb' or 'pcbway'.")
    if format != "generic" and include_dnp:
        raise ValueError("include_dnp needs format 'generic': fab BOMs have no DNP column.")
    cli.check_output_path(output_path)
    parts = cli.schematic_parts(file_path)
    if format == "generic":
        report = bom.write_generic_bom(parts, output_path, include_dnp)
    else:
        report = bom.write_fab_bom(parts, output_path, format)
    return {"output_path": output_path, "bom_lines": report["bom_lines"],
            "bom_missing_lcsc": report["bom_missing_lcsc"]}


# ── PCB Tools ────────────────────────────────────────────────────────────────


@mcp.tool()
def pcb_read(
    file_path: str,
    sections: list[str] | None = None,
    region: list[float] | None = None,
    layer: str | None = None,
    net: str | None = None,
    refs: list[str] | None = None,
) -> dict:
    """Read a .kicad_pcb file: all of it, or the items that match every filter given.

    A whole board can be hundreds of kilobytes. Use pcb_list_footprints and
    pcb_list_nets for an overview, then filters here for the details.

    Args:
        file_path: Path to the .kicad_pcb file.
        sections: What to return: "nets", "footprints" (with pads), "traces"
            (straight and curved), "vias", "zones" (copper zones and rule areas),
            "board_outline", "board_cutouts", "other_outlines", "texts",
            "graphics" (lines, shapes, dimensions and images, those on Edge.Cuts
            too) and "layers". Default: all but the last three; with refs only
            footprints, and with net the first five.
        region: [x1, y1, x2, y2] in mm. Keeps footprints whose origin or a pad's
            center is inside, and other items whose bounding box reaches in.
        layer: Keeps tracks, zones, texts and graphics on this layer, vias that
            reach it, and footprints placed on that side ("F.Cu" or "B.Cu").
        net: Exact net name. Keeps its tracks, vias and zones, and footprints
            with a pad on it. Texts and graphics are not affected.
        refs: Reference designators of the footprints to keep.

    Returns the sections, the board thickness, and "counts", the size of every
    section of the whole board. Positions are in mm with Y down, angles in
    degrees. A pad has "position" relative to its footprint before rotation and
    "absolute_position" on the board. A trace with "mid" is an arc through that
    point. "not_allowed" marks a zone as a rule area. Curved edges in outlines
    are given as short lines. Flags such as "locked", "dnp" and "filled" appear
    only when true, and unset values are left out. Fails on an unknown section,
    layer or net.
    """
    logger.info("pcb_read: %s", file_path)
    return board_read.read_board(file_path, sections, region, layer, net, refs)


@mcp.tool()
def pcb_list_footprints(
    file_path: str,
    region: list[float] | None = None,
    layer: str | None = None,
    net: str | None = None,
    refs: list[str] | None = None,
) -> dict:
    """List the footprints on a board, one short entry each, without their pads.

    Args:
        file_path: Path to the .kicad_pcb file.
        region: Only those with their origin or a pad's center in
            [x1, y1, x2, y2], in mm.
        layer: Only those on this side, "F.Cu" or "B.Cu".
        net: Only those with a pad on this net (exact name).
        refs: Only these reference designators.

    Returns {footprints, count}, sorted by reference. Each has ref, value, lib,
    x and y (mm), rotation (degrees), layer, pads (how many), and dnp and locked
    when true. Those that share a reference also have their uuid, which the
    editing tools accept in place of the reference.
    """
    found = board_read.list_footprints(file_path, region, layer, net, refs)
    return {"footprints": found, "count": len(found)}


@mcp.tool()
def pcb_list_nets(file_path: str, query: str | None = None) -> dict:
    """List a board's nets with how much copper each has.

    Args:
        file_path: Path to the .kicad_pcb file.
        query: Only nets whose name contains this text, ignoring case.

    Returns {nets, count}. Each net has name, pads, traces, vias and zones, all
    but the name being numbers of items.
    """
    found = board_read.list_nets(file_path, query)
    return {"nets": found, "count": len(found)}


@mcp.tool()
def pcb_repair_uuids(file_path: str, dry_run: bool = False) -> dict:
    """Give items that share a UUID their own.

    Boards that went through older KiCad versions can hold many copies of one
    UUID, mostly on the pads and texts of footprints that were duplicated.
    Tools that find items by UUID refuse to guess between them. The first item
    keeps the UUID and the others get new ones, and groups are updated. UUIDs
    read before the repair may be out of date after it.

    Args:
        file_path: Path to the .kicad_pcb file.
        dry_run: Report what would change without writing the file.

    Returns {dry_run, shared_uuids, renumbered, renumbered_by_type,
    group_members_remapped, warnings}. warnings names groups and DRC exclusions
    whose item can't be determined.
    """
    logger.info("pcb_repair_uuids: %s dry_run=%s", file_path, dry_run)
    return board_repair.repair_uuids(file_path, dry_run)


@mcp.tool()
def pcb_upgrade_format(file_path: str) -> dict:
    """Convert a board saved by KiCad 5 or older to the installed KiCad's format.

    The other board tools can't read such boards. KiCad itself loads and saves
    the board, and moves its net classes and design rules to the .kicad_pro.
    KiCad 5 can't open the result, so keep a copy of the original.

    Args:
        file_path: Path to the .kicad_pcb file.

    Returns {converted, from_version, to_version, footprints}. converted is
    False, and nothing is written, if the format is not that old.
    """
    logger.info("pcb_upgrade_format: %s", file_path)
    return cli.upgrade_board(file_path)


@mcp.tool()
def pcb_place_footprint(
    file_path: str,
    footprint_lib: str,
    reference: str,
    value: str,
    x: float,
    y: float,
    rotation: float = 0,
    layer: str = "F.Cu",
) -> dict:
    """Place a footprint on the PCB.

    Args:
        file_path: Path to the .kicad_pcb file (created if it doesn't exist).
        footprint_lib: Footprint library ID (e.g., "Resistor_SMD:R_0603_1608Metric").
        reference: Reference designator (e.g., "R1").
        value: Component value (e.g., "10K").
        x: X position in mm.
        y: Y position in mm.
        rotation: Footprint orientation in degrees (default 0).
        layer: "F.Cu" or "B.Cu" (default "F.Cu"); back-side parts are mirrored
               like KiCad's flip.

    Fails if the footprint isn't in KiCad's libraries or the reference exists.

    Returns the UUID of the placed footprint.
    """
    logger.info("pcb_place_footprint: %s %s at (%s,%s)", footprint_lib, reference, x, y)
    uuid = pcb.place_footprint(file_path, footprint_lib, reference, value, x, y, rotation, layer)
    return {"uuid": uuid}


@mcp.tool()
def pcb_move_footprint(
    file_path: str, reference: str, x: float, y: float, rotation: float | None = None
) -> dict:
    """Move an existing footprint to a new position.

    Args:
        file_path: Path to the .kicad_pcb file.
        reference: Reference designator of the footprint to move, or its UUID
            if several share the reference.
        x: New X position in mm.
        y: New Y position in mm.
        rotation: New rotation in degrees (optional, keeps current if not specified).

    Returns whether the footprint was found and moved.
    """
    found = pcb.move_footprint(file_path, reference, x, y, rotation)
    return {"moved": found}


@mcp.tool()
def pcb_add_trace(
    file_path: str,
    net_name: str,
    layer: str,
    width: float,
    points: list[list[float]],
) -> dict:
    """Add copper trace segments between points.

    Args:
        file_path: Path to the .kicad_pcb file.
        net_name: Net name for the trace.
        layer: Copper layer enabled on this board, by its standard name (e.g.,
            "F.Cu", "In1.Cu") even if the board renames it.
        width: Trace width in mm, greater than 0.
        points: List of at least 2 [x, y] coordinate pairs in mm.

    Returns the UUID of the last trace segment.
    """
    uuid = pcb.add_trace(file_path, net_name, layer, width, points)
    return {"uuid": uuid}


@mcp.tool()
def pcb_add_via(
    file_path: str,
    net_name: str,
    x: float,
    y: float,
    size: float = 0.8,
    drill: float = 0.4,
    via_type: str = "through",
    layers: list[str] | None = None,
) -> dict:
    """Add a via at a position.

    Args:
        file_path: Path to the .kicad_pcb file.
        net_name: Net name for the via.
        x: X position in mm.
        y: Y position in mm.
        size: Via pad size in mm (default 0.8).
        drill: Via drill size in mm (default 0.4). Must be smaller than size.
        via_type: "through" (default), "blind" (one outer layer to an inner one),
            "buried" (between inner layers) or "micro" (between neighbouring
            layers). Many fabs charge extra for, or don't make, the last three.
        layers: First and last copper layer, e.g. ["F.Cu", "In1.Cu"]. Required
            for every type but "through".

    Returns the UUID of the via.
    """
    uuid = pcb.add_via(file_path, net_name, x, y, size, drill, via_type, layers)
    return {"uuid": uuid}


@mcp.tool()
def pcb_add_zone(
    file_path: str,
    net_name: str,
    layer: str | list[str],
    outline_points: list[list[float]],
    fill_type: str = "solid",
    priority: int = 0,
    pad_connection: str = "thermal",
    clearance: float = 0.5,
) -> dict:
    """Add a copper zone/pour.

    Args:
        file_path: Path to the .kicad_pcb file.
        net_name: Net name for the zone (e.g., "GND").
        layer: Copper layer enabled on this board, by its standard name (e.g.,
            "B.Cu", "In1.Cu") even if the board renames it. A list of layers makes
            one zone that covers them all; "*.Cu" means every copper layer.
        outline_points: List of at least 3 [x, y] pairs in mm defining the zone
            boundary. It is closed automatically.
        fill_type: "solid" (default) or "hatch".
        priority: Whole number >= 0; higher fills first where zones overlap
            (default 0).
        pad_connection: "thermal" (default), "solid" for high-current pads,
            "none", or "thru_hole_only" (thermal on through holes, solid on
            other pads).
        clearance: Zone clearance in mm (default 0.5).

    Returns the UUID of the zone. pcb_update_zone changes its other settings;
    pcb_add_keepout adds an area without copper.
    """
    uuid = pcb.add_zone(file_path, net_name, layer, outline_points, fill_type,
                        priority, pad_connection, clearance)
    return {"uuid": uuid}


@mcp.tool()
def pcb_set_board_outline(
    file_path: str,
    outline_points: list[list[float]] | None = None,
    corner_radius: float = 0,
    circle: list[float] | None = None,
    cutouts: list[dict] | None = None,
) -> dict:
    """Set the board outline, replacing everything drawn on Edge.Cuts, cutouts included.

    Args:
        file_path: Path to the .kicad_pcb file (created if it doesn't exist).
        outline_points: List of at least 3 [x, y] pairs in mm defining the board
            boundary. It is closed automatically.
        corner_radius: Radius in mm to round every corner with (default 0, sharp).
            Fails if an edge is too short for it.
        circle: [center x, center y, radius] in mm for a round board, instead of
            outline_points.
        cutouts: Openings inside the board, each {"points": [[x, y], ...],
            "corner_radius": r} (radius optional) or {"circle": [x, y, r]}. They
            must be entirely inside the outline and not overlap.

    Returns whether the outline was set successfully. To add openings later
    without replacing the outline, use pcb_add_board_cutouts.
    """
    ok = pcb.set_board_outline(file_path, outline_points, corner_radius, circle, cutouts or ())
    return {"success": ok}


@mcp.tool()
def pcb_add_board_cutouts(file_path: str, cutouts: list[dict]) -> dict:
    """Add openings inside the existing board outline (slots, windows, large holes).

    Args:
        file_path: Path to the .kicad_pcb file.
        cutouts: Each {"points": [[x, y], ...], "corner_radius": r} (radius
            optional) or {"circle": [center x, center y, radius]}, in mm.

    Fails without changing anything if one isn't entirely inside the outline or
    overlaps another. Returns the UUIDs of the shapes of each cutout, which
    pcb_delete_graphics can remove.
    """
    return {"uuids": board_edit.add_board_cutouts(file_path, cutouts)}


@mcp.tool()
def pcb_assign_net_to_pad(
    file_path: str, footprint_ref: str, pad_number: str, net_name: str
) -> dict:
    """Assign a net to a specific pad on a footprint.

    Args:
        file_path: Path to the .kicad_pcb file.
        footprint_ref: Reference designator of the footprint, or its UUID if
            several share the reference.
        pad_number: Pad number (e.g., "1", "2").
        net_name: Net name to assign.

    Returns whether the pad was found and updated.
    """
    ok = pcb.assign_net_to_pad(file_path, footprint_ref, pad_number, net_name)
    return {"assigned": ok}


@mcp.tool()
def pcb_add_mounting_hole(
    file_path: str, x: float, y: float, drill_size: float = 3.2, pad_size: float | None = None,
    plated: bool = True,
) -> dict:
    """Add a mounting hole footprint (references H1, H2, ...).

    Uses KiCad's MountingHole library footprint when one matches (a 3.2 mm
    drill gives MountingHole_3.2mm_M3_Pad, or MountingHole_3.2mm_M3 if it isn't
    plated), otherwise generates one.

    Args:
        file_path: Path to the .kicad_pcb file.
        x: X position in mm.
        y: Y position in mm.
        drill_size: Drill diameter in mm (default 3.2).
        pad_size: Pad diameter in mm, larger than the drill (default: the library
            footprint's, or 2x drill). Only for a plated hole.
        plated: True (default) for a hole with copper around it, which can be
            given a net; False for a bare hole (NPTH).

    Returns the UUID of the mounting hole.
    """
    uuid = pcb.add_mounting_hole(file_path, x, y, drill_size, pad_size, plated)
    return {"uuid": uuid}


@mcp.tool()
def pcb_place_footprint_array(
    file_path: str,
    footprint_lib: str,
    reference_prefix: str,
    value: str,
    count: int,
    pattern: str = "grid",
    start_x: float = 50.0,
    start_y: float = 50.0,
    spacing_x: float = 5.0,
    spacing_y: float = 5.0,
    columns: int | None = None,
    radius: float = 20.0,
    rotation: float = 0,
    layer: str = "F.Cu",
    start_index: int = 1,
) -> dict:
    """Place an array of identical footprints in a grid or circular pattern.

    Args:
        file_path: Path to the .kicad_pcb file (created if it doesn't exist).
        footprint_lib: Footprint library ID (e.g., "Resistor_SMD:R_0603_1608Metric").
        reference_prefix: Reference prefix (e.g., "R" produces R1, R2, ...).
        value: Component value for all instances.
        count: Number of footprints to place (at least 1).
        pattern: "grid" or "circular" (default "grid").
        start_x: Origin X for grid, or center X for circular.
        start_y: Origin Y for grid, or center Y for circular.
        spacing_x: Grid X spacing in mm (grid only).
        spacing_y: Grid Y spacing in mm (grid only).
        columns: Grid columns before wrapping, at least 1 (default: single row).
        radius: Circle radius in mm (circular only).
        rotation: Base rotation in degrees.
        layer: Placement layer (default "F.Cu").
        start_index: Starting reference number (default 1).

    Returns JSON with list of UUIDs.
    """
    logger.info("pcb_place_footprint_array: %s x%d %s", footprint_lib, count, pattern)
    uuids = pcb.place_footprint_array(
        file_path, footprint_lib, reference_prefix, value, count,
        pattern, start_x, start_y, spacing_x, spacing_y, columns,
        radius, rotation, layer, start_index,
    )
    return {"uuids": uuids, "count": len(uuids)}


@mcp.tool()
def project_create(
    file_path: str,
    copper_layers: int = 2,
    board_width: float | None = None,
    board_height: float | None = None,
    outline_points: list[list[float]] | None = None,
    fab_preset: str | None = None,
) -> dict:
    """Create a KiCad project: .kicad_pro, an empty schematic and an empty board.

    Args:
        file_path: Path of the .kicad_pro to create; the schematic and board get
            the same name. The folder is created if it doesn't exist.
        copper_layers: 2 (default), 4, 6, ... up to 32. More than 2 needs the
            pcbnew Python module.
        board_width, board_height: Size in mm of a rectangular board outline
            with its top left corner at (50, 50). Give both or neither.
        outline_points: Corners [[x, y], ...] in mm of another outline instead.
        fab_preset: Start with a manufacturer's limits as board constraints; see
            project_apply_fab_preset for the names.

    Fails without changing anything if one of the three files exists. Returns
    the paths of the project, schematic and board.
    """
    logger.info("project_create: %s", file_path)
    if (board_width is None) != (board_height is None):
        raise ValueError("Give both board_width and board_height, or neither.")
    outline = [tuple(p) for p in outline_points] if outline_points is not None else None
    if board_width is not None:
        if outline is not None:
            raise ValueError("Give either a board size or outline_points, not both.")
        outline = newproject.rectangle(board_width, board_height)
    return newproject.create_project(file_path, copper_layers, outline, fab_preset)


@mcp.tool()
def project_add_library(
    file_path: str,
    library_path: str,
    name: str | None = None,
    description: str = "",
    replace: bool = False,
) -> dict:
    """Register a symbol or footprint library in the project's library table.

    Its items can then be used as "name:item", here and in KiCad. KiCad has to
    reopen the project to see it.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        library_path: A .kicad_sym file or a .pretty folder. Inside the project
            or relative to its folder, it is stored with ${KIPRJMOD} so that the
            project can be moved.
        name: Nickname (default: the file name without suffix).
        description: Text for KiCad's library manager.
        replace: Let an existing nickname in this table point to this library.
            Otherwise that is an error.

    Returns status ("added", "replaced" or "unchanged"), kind, name, uri, table,
    and a note if it hides one of KiCad's own libraries.
    """
    logger.info("project_add_library: %s", library_path)
    return newproject.add_library(file_path, library_path, name, description, replace)


@mcp.tool()
def project_delete_net_class(file_path: str, name: str) -> dict:
    """Delete a net class. Its nets go back to the Default class.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        name: Net class name. "Default" can't be deleted.

    Returns the name and the net-name patterns that were assigned to it.
    """
    logger.info("project_delete_net_class: %s", name)
    return project.delete_net_class(file_path, name)


@mcp.tool()
def project_get_design_rules(file_path: str) -> dict:
    """Read the board-wide constraints (KiCad Board Setup > Constraints).

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.

    Returns rules, with a value for every key project_set_design_rules accepts
    (mm; min_resolved_spokes is a count), and defaults: the keys that the
    project doesn't set, for which KiCad's default is given.
    """
    return project.get_design_rules(file_path)


@mcp.tool()
def project_apply_fab_preset(file_path: str, preset: str) -> dict:
    """Set the board constraints to a manufacturer's limits, for DRC to check.

    Presets (1 oz copper, limits without surcharge, from
    https://jlcpcb.com/capabilities/pcb-capabilities on 2026-12-24):
    - "jlcpcb-2layer": track and clearance 0.1 mm
    - "jlcpcb-4layer": track and clearance 0.09 mm (4 or more layers)
    Both: hole 0.2, via 0.45, hole to hole 0.2, hole to copper 0.2, copper to
    edge 0.2, silkscreen to pad 0.15, text 1.0 high and 0.15 thick.

    These are limits, not recommended values, and overwrite the constraints of
    the same name. Net classes and other constraints stay as they are.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        preset: Name of the preset.

    Returns the constraints now stored, net_classes_below_limits ([{net_class,
    setting, value, minimum}]) and notes on limits KiCad can't express this way.
    """
    logger.info("project_apply_fab_preset: %s", preset)
    return fab.apply_preset(file_path, preset)


@mcp.tool()
def project_get_custom_rules(file_path: str) -> dict:
    """Read the project's custom DRC rules (<project>.kicad_dru).

    To change one rule, edit text and pass all of it to project_set_custom_rules.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.

    Returns path, exists, text (the whole file) and rules ([{name, condition,
    layer, severity, constraints}]; only what a rule has).
    """
    return project.get_custom_rules(file_path)


@mcp.tool()
def project_list_net_classes(file_path: str) -> dict:
    """List net classes and their net-name patterns from the project file.

    A design without a project file has KiCad's defaults: one class, Default.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.

    Returns {classes: [{name, clearance, track_width, via_diameter, via_drill, ...}],
    patterns: [{netclass, pattern}]}.
    """
    return project.list_net_classes(file_path)


@mcp.tool()
def project_set_net_class(
    file_path: str,
    name: str,
    nets: list[str] | None = None,
    clearance: float | None = None,
    track_width: float | None = None,
    via_diameter: float | None = None,
    via_drill: float | None = None,
) -> dict:
    """Create or update a net class and assign nets to it (mm).

    A new class starts as a copy of Default. Nets are matched by exact name
    (as they appear on the board, e.g. "/VBAT", "GND") and removed from other
    classes. Passing nets replaces the class's list; omitting it keeps it.
    Freerouting and DRC use these widths and clearances.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        name: Net class name (e.g. "Power").
        nets: Net names to assign to this class.
        clearance, track_width, via_diameter, via_drill: Values in mm.

    Creates the .kicad_pro if the board or schematic doesn't have one yet.

    Returns the class settings and its nets.
    """
    logger.info("project_set_net_class: %s nets=%s", name, nets)
    return project.set_net_class(
        file_path, name, nets, clearance, track_width, via_diameter, via_drill,
    )


@mcp.tool()
def project_set_design_rules(file_path: str, rules: dict[str, float]) -> dict:
    """Set board-wide constraints (KiCad Board Setup > Constraints), in mm.

    Valid keys: min_clearance, min_connection, min_copper_edge_clearance,
    min_hole_clearance, min_hole_to_hole, min_microvia_diameter,
    min_microvia_drill, min_resolved_spokes, min_silk_clearance,
    min_text_height, min_text_thickness, min_through_hole_diameter,
    min_track_width, min_via_annular_width, min_via_diameter,
    solder_mask_to_copper_clearance.

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        rules: Mapping of rule key to value. min_resolved_spokes is a count, the
            rest are mm. Values KiCad would ignore as out of range are an error.

    Creates the .kicad_pro if the board or schematic doesn't have one yet.

    Returns the full set of stored constraints.
    """
    logger.info("project_set_design_rules: %s", rules)
    return project.set_design_rules(file_path, rules)


@mcp.tool()
def project_set_custom_rules(file_path: str, rules: str) -> dict:
    """Write the project's custom DRC rules file (<project>.kicad_dru).

    Uses KiCad's custom rule syntax; replaces the whole file. Example:
    (rule "U1 thermal vias" (condition "A.memberOfFootprint('U1')")
      (constraint hole_size (min 0.2mm)))
    Board constraints set with project_set_design_rules are hard floors that
    rules cannot go below: to allow a smaller value for one part, lower the
    floor and add a rule restoring it elsewhere, e.g.
    (condition "!A.memberOfFootprint('U1')") (constraint hole_size (min 0.3mm)).

    Args:
        file_path: Path to the .kicad_pro, .kicad_pcb or .kicad_sch file.
        rules: Rule definitions; "(version 1)" is prepended if missing.

    Returns the path written.
    """
    logger.info("project_set_custom_rules")
    return {"path": project.set_custom_rules(file_path, rules)}


@mcp.tool()
def pcb_fill_zones(file_path: str) -> dict:
    """Fill all copper zones using KiCad's zone filler and save the board.

    Zone outlines added with pcb_add_zone have no copper until filled. Run
    this before DRC or Gerber export (pcb_export_manufacturing refills
    automatically). Requires the pcbnew Python module.

    Args:
        file_path: Path to the .kicad_pcb file.

    Returns {filled_zones: count}.
    """
    logger.info("pcb_fill_zones: %s", file_path)
    return cli.fill_zones(file_path)


@mcp.tool()
def pcb_set_copper_layers(
    file_path: str, count: int, power_layers: list[str] | None = None,
) -> dict:
    """Set the copper layer count (2, 4, 6, ...) and mark power-plane layers.

    Uses KiCad's pcbnew API, which also writes the layer table and stackup.
    Layers in power_layers (e.g. ["In1.Cu"]) become type "power": Freerouting
    keeps signal traces off them and lets vias pass through. Add a zone on
    that layer (pcb_add_zone) for the plane itself. Requires pcbnew.

    Args:
        file_path: Path to the .kicad_pcb file.
        count: Number of copper layers (even, >= 2).
        power_layers: Inner layers to mark as power planes.

    Returns {copper_layers, power_layers}.
    """
    logger.info("pcb_set_copper_layers: %s count=%s power=%s", file_path, count, power_layers)
    return cli.set_copper_layers(file_path, count, power_layers)


@mcp.tool()
def pcb_set_zone_net(file_path: str, zone_uuid: str, net_name: str) -> dict:
    """Assign a net to an existing copper zone.

    Args:
        file_path: Path to the .kicad_pcb file.
        zone_uuid: UUID of the zone to update.
        net_name: Net name to assign (e.g., "GND").

    Returns whether the zone was found and updated. Fails if several zones share
    the UUID (see pcb_repair_uuids) or the zone is a rule area.
    """
    logger.info("pcb_set_zone_net: zone %s -> %s", zone_uuid, net_name)
    ok = pcb.set_zone_net(file_path, zone_uuid, net_name)
    return {"updated": ok}


@mcp.tool()
def pcb_flip_footprint(
    file_path: str, reference: str, to_layer: str = "B.Cu"
) -> dict:
    """Flip a footprint to the opposite side of the board.

    Behaves like pressing F in KiCad: mirrors pads, graphics and text,
    adjusts the orientation, and swaps all front/back layers.

    Args:
        file_path: Path to the .kicad_pcb file.
        reference: Reference designator of the footprint to flip, or its UUID
            if several share the reference.
        to_layer: Target layer (default "B.Cu").

    Returns whether the footprint was found and flipped.
    """
    logger.info("pcb_flip_footprint: %s -> %s", reference, to_layer)
    ok = pcb.flip_footprint(file_path, reference, to_layer)
    return {"flipped": ok}


@mcp.tool()
def pcb_autoroute(
    file_path: str,
    freerouting_jar: str | None = None,
    timeout: int = 300,
    strategy: str = "freerouting",
    max_passes: int = 20,
    ignore_net_classes: list[str] | None = None,
    keep_existing_tracks: bool = False,
    refill_zones: bool = False,
) -> dict:
    """Route a PCB automatically.

    The board stays locked while routing, so other edits to it have to wait or
    fail; other files and read-only tools are not affected.

    Strategies:
    - "freerouting" (default): Freerouting (requires the pcbnew Python
      module). Errors are reported; there is no silent fallback.
      "auto" is an alias.
    - "simple": rough L-shaped routing with no obstacle avoidance. Expect DRC
      errors; use it only as a starting point.

    Freerouting works on a copy: only tracks and vias change in the board, and
    nothing at all if it fails. Existing unlocked tracks and vias may be moved
    or replaced unless keep_existing_tracks is set. A board needs a closed
    outline and footprints with unique references.

    The simple router chains each net's pads with L-shaped tracks on a layer
    both pads reach. If a GND zone exists, surface-mount GND pads get a short
    stub and a via next to the pad. Power nets use 0.4mm tracks, signals 0.25mm.

    Args:
        file_path: Path to the .kicad_pcb file.
        freerouting_jar: A freerouting.jar to run with Java. By default
            FREEROUTING_JAR, or else the standalone version 2.6.0, which needs no
            Java and is downloaded once and verified.
        timeout: Seconds Freerouting may route (default 300). When they are over,
            what it has routed so far is kept. It is killed, without changing
            the board, if it hasn't stopped 60 s later.
        strategy: "freerouting" or "simple".
        max_passes: Limit on Freerouting's routing passes (default 20). It stops
            earlier when everything is routed or nothing improves.
        ignore_net_classes: Net classes Freerouting leaves unrouted, e.g.
            ["GND"] when pours and stitching vias connect ground. Freerouting
            doesn't see copper zones (it would treat them as obstacles), but
            it respects rule areas, except
            to connect a pad inside one, which DRC then reports.
        keep_existing_tracks: Leave all existing tracks and vias as they are and
            only add new ones. Locked ones always stay.
        refill_zones: Refill copper zones around the new tracks and save them.
            Otherwise run pcb_fill_zones afterwards.

    For Freerouting, returns status ("success" only if nothing is left to route,
    otherwise "incomplete"), before and after ({tracks, vias, length_mm,
    unrouted}; unrouted counts missing connections with zones filled),
    unrouted_nets ([{net, missing, example}], up to 50), ignored_nets_unrouted,
    passes, timed_out, zones_refilled and a note on what to do next. For
    "simple", returns status, traces_added, vias_added, nets_routed and unrouted.
    """
    logger.info("pcb_autoroute: %s strategy=%s", file_path, strategy)
    result = routing.autoroute(
        file_path, freerouting_jar, timeout, strategy, max_passes, ignore_net_classes,
        keep_existing_tracks, refill_zones,
    )
    logger.info("pcb_autoroute: %s via %s", result["status"], result["method"])
    return result


@mcp.tool()
def pcb_delete_footprint(
    file_path: str, reference: str | None = None, uuid: str | None = None
) -> dict:
    """Delete a footprint from the PCB by reference or UUID.

    Fails if several footprints match, listing them; then use the UUID, after
    pcb_repair_uuids if they share that too.

    Args:
        file_path: Path to the .kicad_pcb file.
        reference: Reference designator (e.g., "J1", "C2"). Optional if uuid provided.
        uuid: UUID of the footprint. Optional if reference provided.

    Returns whether the footprint was found and deleted.
    """
    result = pcb.delete_footprint(file_path, reference=reference, target_uuid=uuid)
    return result


@mcp.tool()
def pcb_delete_footprints(
    file_path: str,
    references: list[str] | None = None,
    uuids: list[str] | None = None,
) -> dict:
    """Delete multiple footprints in a single operation.

    Fails without deleting anything if several footprints match one entry.

    Args:
        file_path: Path to the .kicad_pcb file.
        references: List of reference designators to delete.
        uuids: List of UUIDs to delete.

    Returns one result per requested reference and UUID, plus deleted_count.
    """
    results = pcb.delete_footprints_batch(file_path, references, uuids)
    deleted_count = sum(1 for r in results if r.get("deleted"))
    return {"results": results, "deleted_count": deleted_count}


@mcp.tool()
def pcb_delete_traces(file_path: str, uuids: list[str]) -> dict:
    """Delete multiple traces, straight or curved, by UUID in a single operation.

    Fails without deleting anything if several traces share a UUID; see
    pcb_repair_uuids.

    Args:
        file_path: Path to the .kicad_pcb file.
        uuids: List of trace UUIDs to delete.

    Returns list of booleans indicating which were found and deleted.
    """
    results = pcb.delete_elements_batch(file_path, uuids, element_type=("segment", "arc"))
    return {"results": results, "deleted_count": sum(results)}


@mcp.tool()
def pcb_delete_vias(file_path: str, uuids: list[str]) -> dict:
    """Delete multiple vias by UUID in a single operation.

    Fails without deleting anything if several vias share a UUID; see
    pcb_repair_uuids.

    Args:
        file_path: Path to the .kicad_pcb file.
        uuids: List of via UUIDs to delete.

    Returns list of booleans indicating which were found and deleted.
    """
    results = pcb.delete_elements_batch(file_path, uuids, element_type="via")
    return {"results": results, "deleted_count": sum(results)}


@mcp.tool()
def pcb_get_footprint(file_path: str, reference: str) -> dict:
    """Get one footprint in detail, with sizes measured by KiCad.

    Args:
        file_path: Path to the .kicad_pcb file.
        reference: Reference designator, or the UUID if several share it.

    Returns what pcb_read gives for a footprint (pads have "absolute_position" on
    the board) plus "bounding_box" and "bounding_box_with_text" as
    [left, top, right, bottom], and "courtyards": side, bounding box, area (mm2)
    and corner points. Positions are in mm. Requires pcbnew.
    """
    return board_queries.footprint_details(file_path, reference)


@mcp.tool()
def pcb_get_net(file_path: str, net: str) -> dict:
    """Get a net's pads and copper, and which pads are still unconnected.

    Args:
        file_path: Path to the .kicad_pcb file.
        net: Exact net name, as listed by pcb_list_nets.

    Returns net_class, pads ("R1.2" with position and copper layers), numbers of
    traces and vias, the traces' length in mm (total, by layer, by width; vias
    add nothing), zones, connected (true when all pads are joined), pad_groups
    (the pads as joined by copper; more than one group means connections are
    missing between them) and loose_tracks (pieces of track or via that reach no
    pad). Filled zones count as copper, unfilled ones don't: there is a "note" if
    that matters. Requires pcbnew.
    """
    return board_queries.net_details(file_path, net)


@mcp.tool()
def pcb_get_statistics(file_path: str) -> dict:
    """Get a summary of a board: size, layers, and counts of everything on it.

    Args:
        file_path: Path to the .kicad_pcb file.

    Returns board (bounding box, width, height, area less cutouts; null if the
    outline isn't closed), thickness, copper_layers, footprints (by side and
    kind), pads, nets, traces (length by layer, min_width), vias by type,
    min_drill, zones (and how many are unfilled), rule_areas and
    unrouted_connections. Lengths in mm, areas in mm2. Requires pcbnew.
    """
    return board_queries.statistics(file_path)


@mcp.tool()
def pcb_check_placement(file_path: str) -> dict:
    """Check where parts are: overlapping courtyards and parts beyond the board edge.

    Quicker than pcb_run_drc and meant for placing parts before routing. It
    doesn't check pads, tracks or heights.

    Args:
        file_path: Path to the .kicad_pcb file.

    Returns ok, overlaps (a, b, side, the shared area in mm2 and its box as
    [left, top, right, bottom]), outside (parts whose courtyard is partly or
    entirely off the board or over a cutout, with outside_percent; normal for
    connectors that stick out), missing_courtyard (parts that couldn't be checked
    for overlap; doesn't affect ok) and outline ("ok", or that it is missing or
    not closed, so nothing could be checked against it). Requires pcbnew.
    """
    return board_queries.check_placement(file_path)


@mcp.tool()
def pcb_move_footprints(file_path: str, moves: list[dict]) -> dict:
    """Move or turn several footprints in a single operation.

    Args:
        file_path: Path to the .kicad_pcb file.
        moves: List of {"reference", "x", "y", "rotation"}. Positions are in mm
            and rotation in degrees; leave out what should stay as it is. A UUID
            works in place of a reference.

    Fails without moving anything if one entry is wrong or not found. Returns
    {moved: count}. Tracks don't move along.
    """
    return {"moved": board_edit.move_footprints(file_path, moves)}


@mcp.tool()
def pcb_set_footprint_flags(
    file_path: str,
    references: list[str],
    locked: bool | None = None,
    dnp: bool | None = None,
    exclude_from_bom: bool | None = None,
    exclude_from_position_files: bool | None = None,
) -> dict:
    """Lock footprints, or mark them "do not populate" or left out of outputs.

    Args:
        file_path: Path to the .kicad_pcb file.
        references: Reference designators (or UUIDs) to change.
        locked: True to lock against moving in KiCad, False to unlock. The tools here move locked parts regardless.
        dnp: Do not populate.
        exclude_from_bom: Leave out of the bill of materials.
        exclude_from_position_files: Leave out of pick-and-place files.

    Flags not given stay as they are. All but locked also exist in the
    schematic, and updating the board from it in KiCad sets them to match, so set
    them there too. Fails without changing anything if a part isn't found.
    Returns {updated: number of footprints}.
    """
    return {"updated": board_edit.set_footprint_flags(
        file_path, references, locked, dnp, exclude_from_bom, exclude_from_position_files)}


@mcp.tool()
def pcb_add_traces(file_path: str, traces: list[dict]) -> dict:
    """Add several traces in a single operation.

    Args:
        file_path: Path to the .kicad_pcb file.
        traces: List of {"net_name", "layer", "width", "points"}, all required
            and as for pcb_add_trace.

    Fails without adding anything if one entry is wrong. Returns uuids, a list
    with the UUIDs of each trace's segments.
    """
    return {"uuids": board_edit.add_traces(file_path, traces)}


@mcp.tool()
def pcb_add_vias(file_path: str, vias: list[dict]) -> dict:
    """Add several vias in a single operation.

    Args:
        file_path: Path to the .kicad_pcb file.
        vias: List of {"net_name", "x", "y", "size", "drill", "via_type",
            "layers"}. Only the first three are required; the rest are as for
            pcb_add_via, with the same defaults.

    Fails without adding anything if one entry is wrong. Returns the UUIDs.
    """
    return {"uuids": board_edit.add_vias(file_path, vias)}


@mcp.tool()
def pcb_add_stitching_vias(
    file_path: str,
    zone_uuid: str,
    spacing: float = 5.0,
    size: float = 0.6,
    drill: float = 0.3,
    clearance: float = 0,
    max_vias: int = 300,
    dry_run: bool = False,
) -> dict:
    """Tie a zone to its net's copper on other layers with a grid of through vias.

    Vias go where the filled zone overlaps filled copper of the same net on at
    least one other layer. They keep the board's and net classes' clearance to
    other nets, holes and the board edge, and stay off pads and out of rule areas
    that bar vias. If the project has custom rules (.kicad_dru), DRC then checks the
    vias on a copy and those that break a rule are left out. Fill zones first
    (pcb_fill_zones). Afterwards refill them, since zones of other nets on layers
    in between have to make room, and run DRC. Running it again adds nothing where
    vias already are.

    Args:
        file_path: Path to the .kicad_pcb file.
        zone_uuid: UUID of a copper zone with a net.
        spacing: Grid pitch in mm (default 5).
        size: Via diameter in mm (default 0.6).
        drill: Drill diameter in mm (default 0.3).
        clearance: Extra-wide clearance in mm to other copper and the edge, used
            where it exceeds the rules (default 0).
        max_vias: Fails if more would be added (default 300).
        dry_run: Return the positions without adding vias.

    Returns net, vias (count), positions, dry_run, and skipped: why the other grid
    points were left out, with counts. Requires pcbnew.
    """
    logger.info("pcb_add_stitching_vias: %s spacing=%s dry_run=%s", zone_uuid, spacing, dry_run)
    return board_edit.add_stitching_vias(
        file_path, zone_uuid, spacing, size, drill, clearance, max_vias, dry_run)


@mcp.tool()
def pcb_add_keepout(
    file_path: str,
    layers: str | list[str],
    outline_points: list[list[float]],
    not_allowed: list[str] | None = None,
    name: str = "",
) -> dict:
    """Add a rule area (keepout), for example under an antenna.

    Args:
        file_path: Path to the .kicad_pcb file.
        layers: A copper layer, a list of them, or "*.Cu" for all.
        outline_points: List of at least 3 [x, y] pairs in mm.
        not_allowed: What to keep out, any of "tracks", "vias", "pads",
            "copperpour" and "footprints". Default: tracks, vias and copperpour.
        name: Optional name.

    Returns the UUID. Refill zones afterwards (pcb_fill_zones).
    """
    kinds = ("tracks", "vias", "copperpour") if not_allowed is None else not_allowed
    return {"uuid": board_edit.add_keepout(file_path, layers, outline_points, kinds, name)}


@mcp.tool()
def pcb_update_zone(
    file_path: str,
    zone_uuid: str,
    name: str | None = None,
    layers: str | list[str] | None = None,
    priority: int | None = None,
    clearance: float | None = None,
    min_thickness: float | None = None,
    pad_connection: str | None = None,
    thermal_gap: float | None = None,
    thermal_bridge_width: float | None = None,
    not_allowed: list[str] | None = None,
    outline_points: list[list[float]] | None = None,
    locked: bool | None = None,
) -> dict:
    """Change settings of a copper zone or rule area. What isn't given stays as it is.

    Args:
        file_path: Path to the .kicad_pcb file.
        zone_uuid: UUID of the zone.
        name: New name; "" removes it.
        layers: A copper layer, a list of them, or "*.Cu".
        priority: Whole number >= 0; higher fills first where zones overlap.
        clearance: Clearance to other nets in mm.
        min_thickness: Thinnest copper to leave, in mm.
        pad_connection: "thermal", "solid", "none" or "thru_hole_only".
        thermal_gap: Gap around thermal pads in mm.
        thermal_bridge_width: Width of thermal spokes in mm; KiCad wants it no
            smaller than min_thickness.
        not_allowed: Only for a rule area: what to keep out; see pcb_add_keepout.
        outline_points: New boundary, at least 3 [x, y] pairs in mm. Holes in the
            old one are dropped.
        locked: Whether it is locked in KiCad.

    Settings from priority to thermal_bridge_width are only for copper zones. Use
    pcb_set_zone_net for the net. Returns updated (false if there is no such zone)
    and needs_refill: the copper stays as it was until pcb_fill_zones.
    """
    result = board_edit.update_zone(
        file_path, zone_uuid, name=name, layers=layers, priority=priority, clearance=clearance,
        min_thickness=min_thickness, pad_connection=pad_connection, thermal_gap=thermal_gap,
        thermal_bridge_width=thermal_bridge_width, not_allowed=not_allowed,
        outline_points=outline_points, locked=locked)
    return {"updated": result is not None, **(result or {})}


@mcp.tool()
def pcb_delete_zones(file_path: str, uuids: list[str]) -> dict:
    """Delete copper zones and rule areas by UUID, with their filled copper.

    Args:
        file_path: Path to the .kicad_pcb file.
        uuids: List of zone UUIDs to delete.

    Fails without deleting anything if several zones share a UUID; see
    pcb_repair_uuids. Returns list of booleans indicating which were found and
    deleted. Refill the remaining zones afterwards (pcb_fill_zones).
    """
    results = pcb.delete_elements_batch(file_path, uuids, element_type="zone")
    return {"results": results, "deleted_count": sum(results)}


@mcp.tool()
def pcb_add_text(
    file_path: str,
    text: str,
    x: float,
    y: float,
    layer: str = "F.SilkS",
    size: float = 1.0,
    thickness: float | None = None,
    rotation: float = 0,
    horizontal: str = "center",
    vertical: str = "center",
    bold: bool = False,
    italic: bool = False,
    mirror: bool | None = None,
    knockout: bool = False,
) -> dict:
    """Add text to a silkscreen, fabrication, copper or other layer.

    Args:
        file_path: Path to the .kicad_pcb file.
        text: The text; newlines make several lines. KiCad fills in variables such
            as ${REVISION}.
        x: X position in mm of the point the text is aligned to.
        y: Y position in mm.
        layer: Any layer but Edge.Cuts (default "F.SilkS"). On copper, the text has
            no net, and DRC checks its clearance.
        size: Letter height and width in mm (default 1).
        thickness: Line thickness in mm (default 15 percent of size, 20 if bold).
        rotation: Degrees, counterclockwise.
        horizontal: "left", "center" or "right" (default "center").
        vertical: "top", "center" or "bottom" (default "center").
        bold: Mark as bold.
        italic: Slanted letters.
        mirror: Mirror the text. By default on for back layers ("B...."), so that
            it reads correctly on the board.
        knockout: Draw a filled box with the letters left out.

    Returns the UUID, which pcb_delete_graphics can remove.
    """
    uuid = board_edit.add_text(
        file_path, text, x, y, layer, size, thickness, rotation, horizontal, vertical,
        bold, italic, mirror, knockout)
    return {"uuid": uuid}


@mcp.tool()
def pcb_add_graphic(
    file_path: str,
    shape: str,
    layer: str,
    start: list[float] | None = None,
    end: list[float] | None = None,
    mid: list[float] | None = None,
    center: list[float] | None = None,
    radius: float | None = None,
    points: list[list[float]] | None = None,
    width: float = 0.15,
    filled: bool = False,
) -> dict:
    """Draw a shape on a layer without copper, such as silkscreen or fabrication.

    Args:
        file_path: Path to the .kicad_pcb file.
        shape: "line" (start, end), "rect" (start and end are opposite corners),
            "circle" (center, radius), "arc" (start, a point mid way along, end) or
            "polygon" (points, at least 3). Give exactly those, as [x, y] in mm.
        layer: Layer name, e.g. "F.SilkS", "B.Fab" or "User.Drawings". For
            Edge.Cuts, prefer pcb_set_board_outline and pcb_add_board_cutouts, which
            check the result.
        width: Line width in mm (default 0.15).
        filled: Fill a rect, circle or polygon.

    Returns the UUID, which pcb_delete_graphics can remove.
    """
    uuid = board_edit.add_graphic(
        file_path, shape, layer, start=start, end=end, mid=mid, center=center, radius=radius,
        points=points, width=width, filled=filled)
    return {"uuid": uuid}


@mcp.tool()
def pcb_delete_graphics(file_path: str, uuids: list[str]) -> dict:
    """Delete texts, shapes, dimensions and images by UUID in a single operation.

    Doesn't touch those that belong to a footprint.

    Args:
        file_path: Path to the .kicad_pcb file.
        uuids: List of UUIDs, from pcb_read with sections "texts" and "graphics".

    Fails without deleting anything if several items share a UUID; see
    pcb_repair_uuids. Returns list of booleans indicating which were found and
    deleted.
    """
    results = pcb.delete_elements_batch(file_path, uuids, element_type=board_edit.GRAPHIC_TAGS)
    return {"results": results, "deleted_count": sum(results)}


@mcp.tool()
def pcb_run_drc(
    file_path: str,
    severity: str | None = None,
    types: list[str] | None = None,
    category: str | None = None,
    limit: int = 100,
    timeout: int = cli.CHECK_TIMEOUT,
) -> dict:
    """Run Design Rules Check (DRC) on a PCB using kicad-cli.

    Also lists unrouted connections, and compares the board with the schematic
    of the same name next to it.

    Args:
        file_path: Path to the .kicad_pcb file.
        severity: Only return "error", "warning" or "exclusion" (violations
            the user excluded in KiCad). Default: all.
        types: Only return these violation types, e.g. ["clearance"].
        category: Only return "violation" (design rules), "unconnected"
            (missing connections) or "parity" (differences with the schematic).
        limit: Return at most this many, errors first (default 100, 0 = all).
        timeout: Max seconds (default 600).

    Returns {violations, count, matching, returned, truncated, counts,
    parity_checked, parity_note}:
    - violations: [{severity, message, location, type, category, sheet, items}];
      items: [{description, uuid, location}] are the objects involved, and the
      top-level location is that of the first (null if there is none).
      Locations are {x, y} in mm. sheet is always null.
    - count: all violations; matching: those that pass the filters.
    - truncated: true if limit cut the list short.
    - counts: {by_severity, by_type, by_category} over all violations,
      whatever the filters and limit.
    - parity_checked: false if there was no usable schematic; parity_note says why.

    Fails if the board can't be loaded. Requires KiCad.
    """
    logger.info("pcb_run_drc: %s", file_path)
    violations, parity_note = cli.run_drc_with_parity(file_path, timeout)
    return {**checks.summarize(violations, severity, types, category, limit),
            "parity_checked": parity_note is None, "parity_note": parity_note}


@mcp.tool()
def pcb_export_image(
    file_path: str,
    output_path: str,
    layers: list[str] | None = None,
    dpi: int = 300,
    region: list[float] | None = None,
    margin: float = 5,
    mirror: bool = False,
    background: str = render.DARK_BACKGROUND,
    return_image: bool = True,
):
    """Draw a PCB as an image, cropped to the board: a file, plus an image to look at.

    Args:
        file_path: Path to the .kicad_pcb file.
        output_path: Output file, .png or .svg. PNG (and the returned image)
            needs rsvg-convert, ImageMagick or Inkscape.
        layers: Layers to draw, bottom to top: later ones cover earlier ones.
            Default: B.Cu, F.Cu, F.SilkS, Edge.Cuts. For the back of a board
            use ["B.Cu", "B.SilkS", "Edge.Cuts"] with mirror=true.
        dpi: Resolution of a PNG file, 10-2400 (default 300). Lowered if needed
            to stay within 8000 pixels a side and 16 megapixels.
        region: Only show [x1, y1, x2, y2] in mm, in board coordinates, to zoom in.
        margin: Space around the board outline in mm (default 5). Ignored with
            region, or if the board has no outline (then everything is shown).
        mirror: Flip left to right, as seen from the back.
        background: Background color of PNG and returned image (default
            "#001023", KiCad's dark one); e.g. "white".
        return_image: Also return the image, about 1568 pixels on its longest
            side independent of dpi (default true).

    Returns {output_path, layers, region_mm, dpi, width_px, height_px} followed
    by the image. The pixel values are only there for PNG files.
    """
    logger.info("pcb_export_image: %s", file_path)
    info, png = render.board_image(file_path, output_path, layers, dpi, region, margin,
                                   mirror, background, return_image)
    return [info, Image(data=png, format="png")] if png else [info]


@mcp.tool()
def pcb_export_pdf(
    file_path: str, output_path: str, layers: list[str] | None = None,
) -> dict:
    """Export board layers as a one-page PDF at 1:1 scale, drawn over each other.

    KiCad draws copper over all other layers here, so pours hide silkscreen
    text. For one layer per page call it once per layer.

    Args:
        file_path: Path to the .kicad_pcb file.
        output_path: Output PDF file path.
        layers: Layers to draw (default: B.Cu, F.Cu, F.SilkS, Edge.Cuts).

    Returns {output_path, layers}.
    """
    logger.info("pcb_export_pdf: %s", file_path)
    return render.board_pdf(file_path, output_path, layers)


@mcp.tool()
def pcb_export_3d(
    file_path: str, output_path: str, format: str = "step",
    timeout: int = cli.EXPORT_3D_TIMEOUT,
) -> dict:
    """Export a 3D model of the PCB with its components.

    Components whose 3D model files are not installed are missing from the result.

    Args:
        file_path: Path to the .kicad_pcb file.
        output_path: Output file path, with the extension of the format.
        format: "step" (.step/.stp, default), "vrml" (.wrl) or "glb" (.glb).
        timeout: Max seconds (default 900).

    Returns {output_path}.
    """
    logger.info("pcb_export_3d: %s format=%s", file_path, format)
    path = cli.export_3d(file_path, output_path, format, timeout)
    return {"output_path": path}


@mcp.tool()
def pcb_export_gerbers(
    file_path: str, output_dir: str, extra_layers: list[str] | None = None,
) -> dict:
    """Export Gerber and drill files for manufacturing.

    Plots what a fab needs: all copper layers of the board, mask, paste,
    silkscreen and Edge.Cuts. Copper zones are plotted as last filled; run
    pcb_fill_zones first if the board changed.

    Args:
        file_path: Path to the .kicad_pcb file.
        output_dir: Output directory for Gerber files.
        extra_layers: More layers to plot, e.g. ["F.Fab", "User.Drawings"].

    Returns {files}: the paths of the files written.
    """
    logger.info("pcb_export_gerbers: %s", file_path)
    files = cli.export_gerbers(file_path, output_dir, extra_layers)
    return {"files": files}


@mcp.tool()
def pcb_export_manufacturing(
    file_path: str,
    output_dir: str,
    format: str = "jlcpcb",
    bom_path: str | None = None,
    exclude_refs: list[str] | None = None,
    schematic_path: str | None = None,
    include_through_hole: bool = False,
    extra_layers: list[str] | None = None,
) -> dict:
    """Export all manufacturing files for a fab house in one call.

    Refills copper zones (saving the board), then generates Gerbers, drill
    files, component placement (CPL) and BOM, and zips them into
    manufacturing.zip. Only files written by this run are zipped.

    The BOM is made from the schematic, with LCSC part numbers from symbol
    fields named LCSC, LCSC Part Number, JLCPCB Part # and similar. Parts marked
    DNP or excluded from the BOM there are left out of both BOM and CPL.

    For JLCPCB format:
    - CPL with columns: Designator, Mid X, Mid Y, Rotation, Layer, in the same
      coordinate frame as the Gerbers
    - BOM with columns: Comment, Designator, Footprint, LCSC Part Number

    Args:
        file_path: Path to the .kicad_pcb file.
        output_dir: Output directory for all manufacturing files.
        format: "jlcpcb" (default), "pcbway" (BOM lists manufacturer part
            numbers), or "raw" (Gerbers, drill and position file; no zip).
        bom_path: BOM CSV to use instead of the schematic. Needs a Reference,
            Refs or Designator column; "R1, R2" and "R1-R4" are understood.
        exclude_refs: Designators to leave out of the CPL and BOM (bare wire
            pads, hand-soldered parts).
        schematic_path: Root schematic for the BOM (default: the .kicad_sch with
            the board's name next to it).
        include_through_hole: Also place through-hole parts (default false: only
            surface-mount parts are in the CPL and BOM).
        extra_layers: Layers to plot besides copper, mask, paste, silkscreen and
            Edge.Cuts, e.g. ["F.Fab"].

    Returns {files, zip_path} and, unless format is "raw":
    - bom_lines: number of BOM lines
    - bom_dropped: parts left out of the BOM because they are not in the CPL
      (through-hole parts, exclude_refs, parts not on the board)
    - bom_missing_lcsc: BOM lines without a part number
    - placed_without_bom: parts in the CPL that no BOM line covers
    - not_fitted: parts left out as DNP or excluded from the BOM
    - warnings: e.g. that the BOM is empty because no schematic was found
    """
    logger.info("pcb_export_manufacturing: %s format=%s", file_path, format)
    return cli.export_manufacturing(
        file_path, output_dir, format, bom_path, exclude_refs=exclude_refs,
        schematic_path=schematic_path, include_through_hole=include_through_hole,
        extra_layers=extra_layers)


# ── Utility Tools ────────────────────────────────────────────────────────────


def _project_dir(project_path: str | None) -> Path | None:
    """Turn a tool's optional project path into the project's directory."""
    if project_path is None:
        return None
    path = Path(project_path).expanduser()
    if not path.exists():
        raise ValueError(f"project_path {project_path!r} does not exist.")
    return libtables.find_project_dir(path)


def _search_libraries(
    kind: str, key: str, query: str, limit: int, project_path: str | None
) -> dict:
    found = library.search_library(kind, query, limit, _project_dir(project_path))
    result = {key: found["results"], "total": found["total"], "truncated": found["truncated"]}
    if found["problems"]:
        result["library_problems"] = found["problems"]
    return result


@mcp.tool()
def list_symbols(query: str, limit: int = 100, project_path: str | None = None) -> dict:
    """Search symbol libraries by name, description and keywords.

    Args:
        query: Space-separated terms (e.g., "2N7000", "dual opamp",
            "n-channel mosfet sot-23"). Every term must match, in any order.
        limit: Maximum number of results (default 100).
        project_path: Project folder, or any file in it. Also searches the
            libraries in the project's sym-lib-table. Without it, only the
            user's global table and KiCad's installed libraries are searched.

    Returns {symbols: ["Device:R", ...], total, truncated}, best match first
    (exact name, then names starting with the query, then other names, then
    description matches). total counts all matches; truncated is true when
    limit cut the list. library_problems appears when project libraries could
    not be searched. Use get_symbol_info for pins and details.
    """
    return _search_libraries("symbol", "symbols", query, limit, project_path)


@mcp.tool()
def list_footprints(query: str, limit: int = 100, project_path: str | None = None) -> dict:
    """Search footprint libraries by name, description and tags.

    Args:
        query: Space-separated terms (e.g., "R_0603", "resistor 0603",
            "QFP 48 0.5mm"). Every term must match, in any order.
        limit: Maximum number of results (default 100).
        project_path: Project folder, or any file in it. Also searches the
            libraries in the project's fp-lib-table. Without it, only the
            user's global table and KiCad's installed libraries are searched.

    Returns {footprints: ["Resistor_SMD:R_0603_1608Metric", ...], total,
    truncated}, best match first. total counts all matches; truncated is true
    when limit cut the list. library_problems appears when project libraries
    could not be searched. Use get_footprint_info for pads and size.
    """
    return _search_libraries("footprint", "footprints", query, limit, project_path)


@mcp.tool()
def get_symbol_info(
    lib_id: str, project_path: str | None = None, include_alternates: bool = False
) -> dict:
    """Describe a library symbol (pins, units, fields) without placing it.

    Args:
        lib_id: Library symbol ID (e.g., "Amplifier_Operational:LM358").
        project_path: Project folder, or any file in it, to use the project's
            own libraries too.
        include_alternates: List each pin's alternate functions (long for
            microcontrollers). By default only their number is given.

    Returns description, keywords, datasheet, footprint (the default, often
    empty), footprint_filters (wildcards for suitable footprint names),
    reference_prefix, value, is_power, unit_count, unit_names, pin_count
    (distinct pin numbers), other_properties, library_path, library_source
    and pins: [{number, name, type, unit, x, y, rotation}].

    Pin positions are the connection points in mm relative to the symbol
    origin with Y pointing UP (on a schematic sheet Y points down; use
    schematic_get_pin_positions for placed symbols). unit 0 means the pin
    belongs to every unit. hidden, alternate_count (or alternates) and
    body_style (2 = alternate drawing) appear only when they apply. Derived symbols are resolved.

    Fails with the reason and similar names if the symbol is not found.
    """
    return libinfo.symbol_info(lib_id, _project_dir(project_path), include_alternates)


@mcp.tool()
def get_footprint_info(lib_id: str, project_path: str | None = None) -> dict:
    """Describe a library footprint (pads, size, 3D models) without placing it.

    Args:
        lib_id: Library footprint ID (e.g., "Resistor_SMD:R_0603_1608Metric").
        project_path: Project folder, or any file in it, to use the project's
            own libraries too.

    All dimensions are in mm relative to the footprint origin, Y pointing down.
    Returns description, tags, attributes (e.g. "smd", "through_hole"),
    pad_count (distinct pad numbers), library_path, library_source and:
      pads: [{number, type, shape, x, y, rotation (degrees), width, height,
        layers}], plus drill {shape, width, height}, shape_offset and
        corner_ratio where they apply. width and height are before rotation.
      courtyard, courtyard_back, body: {x_min, y_min, x_max, y_max, width,
        height} of the outlines on F.CrtYd, B.CrtYd and F.Fab, measured to
        line centres; null when the layer has no outline.
      models: [{path, resolved_path, exists}].

    Fails with the reason and similar names if the footprint is not found.
    """
    return libinfo.footprint_info(lib_id, _project_dir(project_path))


@mcp.tool()
def list_libraries(
    kind: str = "all",
    source: str = "all",
    query: str = "",
    project_path: str | None = None,
) -> dict:
    """List the symbol and footprint libraries available, with any problems.

    Args:
        kind: "symbol", "footprint" or "all" (default).
        source: "project" (the project's library tables), "global" (the
            user's KiCad tables), "installed" (found in KiCad's library
            folder but in no table, so KiCad itself does not offer them), or
            "all" (default; several hundred entries).
        query: Only libraries whose name or description has all these terms.
        project_path: Project folder, or any file in it. Without it, project
            libraries are not listed.

    Returns symbol_libraries and footprint_libraries: [{name, source, path}]
    plus description and, when they apply, type (if not KiCad), warning, and
    problem: why the library cannot be used (disabled, missing file, undefined
    path variable, unsupported type such as Eagle, or hidden by an earlier
    entry with the same name). Also project_dir, global_table_dir, the
    installed library folders and table_problems (tables that can't be read).

    As in KiCad, the project's entry for a name wins over the global one,
    even when it is disabled or broken.
    """
    return libinfo.list_libraries(kind, source, query, _project_dir(project_path))


@mcp.tool()
def get_netlist(
    schematic_path: str,
    format: str = "kicad",
    net: str | None = None,
    ref: str | None = None,
) -> str | dict:
    """Extract the netlist from a schematic: which pins are connected.

    Prefer format "compact", or a net or ref filter: the KiCad netlist also
    repeats all component and library data and gets very long.

    Args:
        schematic_path: Path to the .kicad_sch file (the root sheet for a hierarchy).
        format: "kicad" (default): KiCad's S-expression netlist as text.
            "compact": only the connections, structured as below.
        net: Only this net. "SDA" also finds "/SDA" and "/sheet/SDA"; * and ?
            are wildcards. Implies "compact".
        ref: Only nets connected to this component, e.g. "U1", with all their
            pins. Implies "compact".

    Returns the netlist text, or for compact {nets, net_count, unconnected_pins}:
    nets maps each net name to [{ref, pin, function}] (function is the pin's
    name, left out if it has none); unconnected_pins lists pins in the same form.
    Fails if the net or component does not exist. Requires KiCad.
    """
    if format not in ("kicad", "compact"):
        raise ValueError(f"Unknown format {format!r}; use 'kicad' or 'compact'.")
    if format == "compact" or net is not None or ref is not None:
        return netlist.compact(cli.load_netlist(schematic_path), net, ref)

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp_dir:
        output_path = str(Path(tmp_dir) / "netlist.net")
        cli.export_netlist(schematic_path, output_path)
        return Path(output_path).read_text(encoding="utf-8")


@mcp.tool()
def sync_schematic_to_pcb(
    schematic_path: str, pcb_path: str, delete_extra: bool = False, dry_run: bool = False,
) -> dict:
    """Update PCB from schematic, like KiCad's "Update PCB from Schematic".

    Footprints are matched to symbols by the symbol's UUID (so renumbered parts
    keep their place), then by reference. For each match, the reference, value,
    fields, DNP and exclude-from-BOM flags and all pad nets are brought in line
    with the schematic. If the symbol now asks for another footprint, the old
    one is replaced at the same position, side and rotation. Pads whose symbol
    pin is gone lose their net.

    Missing footprints are added on the front, packed by size beside the board
    outline and grouped by sheet, ready to be moved into place. Tracks, vias
    and zones follow a net when all of its pads moved to one other net (as when
    it is renamed). Unused net declarations are removed. Run DRC afterwards if
    footprints or nets changed under existing tracks.

    If kicad-cli can't export the netlist, only missing footprints of the root
    sheet are added; "netlist_source" and "warnings" say when that happened.

    Args:
        schematic_path: Path to the root .kicad_sch file (sub-sheets are included).
        pcb_path: Path to the .kicad_pcb file (created if it doesn't exist).
        delete_extra: Also delete footprints that aren't in the schematic, except
            locked ones and those marked "not in schematic" (board only). By
            default they are kept and listed in not_in_schematic.
        dry_run: Report what would change without writing anything.

    Returns changed (whether anything did, or would), updated_footprints ([{ref,
    then [old, new] for each of reference, value, footprint, dnp,
    exclude_from_bom and fields.<name> that changed, and linked_to_symbol if its
    link to the symbol or sheet was set}]), added_footprints,
    deleted_footprints, not_in_schematic ([{ref, footprint, uuid}]),
    skipped_footprints ([{ref, reason}]: parts without a usable footprint),
    added_nets, removed_nets, updated_pads and cleared_pads (counts),
    renamed_copper ([{from, to, items}]), stale_copper (tracks, vias and zones on
    nets that no longer have pads), warnings, netlist_source.
    """
    logger.info("sync_schematic_to_pcb: %s -> %s", schematic_path, pcb_path)
    return sync.sync_from_schematic(schematic_path, pcb_path, delete_extra, dry_run)


# ── JLCPCB Tools ────────────────────────────────────────────────────────────


@mcp.tool()
def search_jlcpcb_parts(
    query: str,
    category: str | None = None,
    in_stock: bool = True,
    limit: int = 30,
    package: str | None = None,
    library_type: str | None = None,
) -> dict:
    """Search JLCPCB parts catalog. No authentication needed.

    Args:
        query: Search words, all of which must match (e.g., "STM32F103",
            "0603 10k 1%"). Very short or generic words are rejected.
        category: Optional part type ("resistors", "capacitors", "inductors",
            "diodes", "LEDs", "MOSFETs", "BJTs", "transistors",
            "microcontrollers", "connectors", "crystals", "fuses", "relays",
            "LDOs"), a category from list_jlcpcb_categories, or an exact JLCPCB
            subcategory name (e.g., "Buzzers"). An unknown category is an error.
        in_stock: Only show in-stock parts (default True).
        limit: Max results (default 30). The service gives at most 100.
        package: Only this package, by JLCPCB's exact name and case (e.g.,
            "0603", "SOT-23-5"), as results show it.
        library_type: "basic" or "preferred" for only those parts.

    Returns {parts: [...], count, truncated}, most stocked first. Each part has
    lcsc (number without the "C"), mfr (manufacturer part number), package,
    description, stock, category, subcategory, is_basic and is_preferred (no
    extra assembly fee for basic parts), and price: [{min_qty, max_qty, price}]
    in USD each. truncated means more parts may exist: narrow the
    search with package, library_type or more words.

    Fails with a clear message when the service is unreachable or changed.
    """
    logger.info("search_jlcpcb_parts: %s", query)
    result = jlcpcb.search(query, category, in_stock, limit, package, library_type)
    return {
        "parts": [asdict(p) for p in result.parts],
        "count": len(result.parts),
        "truncated": result.truncated,
    }


@mcp.tool()
def get_jlcpcb_part(lcsc_number: str) -> dict:
    """Get details for a specific JLCPCB part by LCSC number.

    Args:
        lcsc_number: LCSC part number (e.g., "C21190" or "21190").

    Returns {part: {...}} with the fields of search_jlcpcb_parts, or
    {part: null} if not found. Fails if the number is malformed or the
    service is unreachable.
    """
    part = jlcpcb.get_part(lcsc_number)
    return {"part": asdict(part) if part else None}


@mcp.tool()
def list_jlcpcb_categories() -> dict:
    """List JLCPCB's part categories, usable as category in search_jlcpcb_parts.

    Returns {categories: [{category, subcategory}]}. The service names only one
    example subcategory per category; others exist.
    """
    cats = jlcpcb.list_categories()
    return {"categories": cats}


# ── Server entry point ──────────────────────────────────────────────────────


def main() -> None:
    """Run the MCP server."""
    def _handle_shutdown(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s, shutting down...", sig_name)
        os._exit(0)

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    logger.info("KiCad MCP server starting")
    mcp.run()


if __name__ == "__main__":
    main()
