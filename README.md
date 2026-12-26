# KiCad MCP Server

An MCP (Model Context Protocol) server that allows LLMs to programmatically create, read, and modify KiCad schematic (`.kicad_sch`) and PCB layout (`.kicad_pcb`) files.

## Features

- **Schematics**: place symbols, draw wires (also from pin to pin), labels, power symbols, hierarchical sheets, annotation, title blocks, net queries, ERC
- **Boards**: place, move and lock footprints, tracks, vias, zones, keepouts, outlines with rounded corners and cutouts, texts and drawings, stitching vias, placement checks, statistics, DRC
- **Projects**: create a project, net classes, design rules, custom DRC rules, limits of a fab house, library tables
- **Schematic to board**: update a board from its schematic like KiCad does
- **Autorouting** with Freerouting
- **Output**: Gerbers, drill files, BOM and placement files, PDF, 3D models, and images that the client can look at
- **Libraries**: search and describe symbols and footprints from KiCad's, your own and the project's libraries
- **JLCPCB parts search** by keyword, category or LCSC number (no account needed)
- **File-based**: reads and writes KiCad's files directly with a lossless parser, so KiCad doesn't have to be running

## Requirements

- Python 3.10+
- KiCad 8, 9 or 10 (for `kicad-cli`, `pcbnew` and the libraries). The tests run against all three.
- Java 21 or later (optional, for autorouting). [Freerouting](https://github.com/freerouting/freerouting/releases) 2.1.0 is downloaded and verified on first use.
- `rsvg-convert`, Inkscape or ImageMagick (optional, for images the client can look at)

## Installation

```bash
pip install -e ".[dev]"
```

## Running the Server

```bash
python3.13 -m kicad_mcp.server
```

With debug logging:

```bash
KICAD_MCP_LOG_LEVEL=DEBUG python3.13 -m kicad_mcp.server
```

With optional log file:

```bash
KICAD_MCP_LOG_LEVEL=DEBUG KICAD_MCP_LOG_FILE=/tmp/kicad-mcp.log python3.13 -m kicad_mcp.server
```

Use the Python that has KiCad's `pcbnew` module, typically 3.13 with KiCad 8. Autorouting, zone filling and several board queries need it. The server communicates over stdio (MCP protocol) and logs to stderr.

## Usage with Claude Code

Add to your project's `.mcp.json` or `~/.claude.json`:

```json
{
  "mcpServers": {
    "kicad": {
      "command": "python3.13",
      "args": ["-m", "kicad_mcp.server"],
      "env": {
        "PYTHONPATH": "/path/to/kicad-mcp/src",
        "KICAD_SYMBOL_DIR": "/usr/share/kicad/symbols",
        "KICAD_FOOTPRINT_DIR": "/usr/share/kicad/footprints",
        "KICAD_3DMODEL_DIR": "/usr/share/kicad/3dmodels"
      }
    }
  }
}
```

Use the Python version that has KiCad's `pcbnew` module (typically Python 3.13 on Fedora with KiCad 8). Update the `PYTHONPATH` to point to where you cloned this repo.

## Environment Variables

| Variable | Description | Default |
|---|---|---|
| `KICAD_SYMBOL_DIR` | KiCad symbol library directory (falls back to the installed version's own variable, e.g. `KICAD8_SYMBOL_DIR`) | `/usr/share/kicad/symbols` |
| `KICAD_FOOTPRINT_DIR` | KiCad footprint library directory (falls back to the installed version's own variable, e.g. `KICAD8_FOOTPRINT_DIR`) | `/usr/share/kicad/footprints` |
| `KICAD_3DMODEL_DIR` | KiCad 3D model directory | `/usr/share/kicad/3dmodels` |
| `KICAD_MCP_LOG_LEVEL` | Log level (DEBUG, INFO, WARNING, ERROR) | `INFO` |
| `KICAD_MCP_LOG_FILE` | Optional log file path | *(stderr only)* |
| `FREEROUTING_JAR` | Path to Freerouting JAR file | 2.1.0, downloaded to `~/.cache/kicad-mcp/` |
| `KICAD_MCP_LOCK_TIMEOUT` | Seconds an edit waits for another edit of the same file | `30` |
| `KICAD_MCP_LOCK_DIR` | Folder for lock files; must be the same for all servers | `~/.cache/kicad-mcp/locks` |

## Tools (107)

### Schematic (42)
| Tool | Description |
|---|---|
| `schematic_read` | Read and parse a .kicad_sch file |
| `schematic_place_symbol` | Place a component symbol in the schematic |
| `schematic_place_symbols` | Place several component symbols in one operation (one file read/write cycle) |
| `schematic_add_wire` | Add a wire between a series of (x, y) points |
| `schematic_add_wires` | Add several wires in one operation (one file read/write cycle) |
| `schematic_move_wire` | Redraw one wire segment along new points |
| `schematic_connect_pins` | Draw a wire between two pins that touches no other pin, wire end or label |
| `schematic_get_net` | Find which net a pin or a position is on, and the net's other pins |
| `schematic_unconnected_pins` | List pins that connect to nothing, from kicad-cli's netlist |
| `schematic_add_junction` | Connect all wires that meet or cross at a point, with a junction dot |
| `schematic_add_missing_junctions` | Connect every wire end or pin that lies on the middle of a wire |
| `schematic_add_label` | Add a net label at a position in the schematic |
| `schematic_add_power_symbol` | Add a power port symbol (GND, +3V3, +5V, etc.) at a position |
| `schematic_add_global_label` | Add a global label for inter-sheet connectivity |
| `schematic_add_hierarchical_label` | Add a hierarchical label: connects a net to the sheet pin of that name |
| `schematic_move_label` | Move and/or rotate a local, global or hierarchical label |
| `schematic_add_sheet` | Add a sheet symbol for another schematic file, creating that file if needed |
| `schematic_add_sheet_pins` | Add pins to a sheet symbol, to connect to the hierarchical labels inside it |
| `schematic_add_text` | Add a text note to the schematic. It has no electrical meaning |
| `schematic_set_title_block` | Change the title block of one sheet. Each schematic file has its own |
| `schematic_set_symbol_flags` | Set whether a part is fitted, in the BOM, on the board and simulated |
| `schematic_delete` | Delete any schematic element by UUID |
| `schematic_add_labels` | Add multiple net labels in a single operation (one file read/write cycle) |
| `schematic_delete_many` | Delete multiple schematic elements by UUID in a single operation |
| `schematic_add_power_symbols` | Add multiple power symbols in a single operation (one file read/write cycle) |
| `schematic_get_pin_positions` | Get the actual pin endpoint positions for a component in schematic coordinates |
| `schematic_add_no_connect` | Add a no-connect (X) flag at a pin position |
| `schematic_add_no_connects` | Add multiple no-connect flags in a single operation |
| `schematic_modify_lib_symbol_pin` | Modify a pin's electrical type in the schematic's lib_symbols section |
| `schematic_annotate` | Assign reference designators to unannotated symbols |
| `schematic_move_symbol` | Move an existing schematic symbol to a new position |
| `schematic_add_lib_symbol` | Add a custom symbol definition to the schematic's lib_symbols section |
| `schematic_delete_lib_symbol` | Delete an unused symbol definition from the schematic's lib_symbols section |
| `schematic_cleanup_lib_symbols` | Remove all orphaned lib_symbol definitions with no matching instances |
| `schematic_set_symbol_property` | Set a property on a placed symbol instance without disturbing pins/wires |
| `schematic_set_lib_symbol_property` | Set a property on a lib_symbol definition (the default for new instances) |
| `schematic_list_symbols` | Return a thin listing of all placed symbols (no pin details) |
| `schematic_rename_label` | Rename all labels matching old_name to new_name, preserving UUIDs |
| `schematic_run_erc` | Run Electrical Rules Check (ERC) on a schematic using kicad-cli |
| `schematic_export_image` | Draw a schematic's sheets as images: files on disk, plus images to look at |
| `schematic_export_pdf` | Export a schematic as a PDF with one page per sheet |
| `schematic_export_bom` | Export a bill of materials (CSV) from a schematic, all sheets included |

### PCB (45)
| Tool | Description |
|---|---|
| `pcb_read` | Read a .kicad_pcb file: all of it, or the items that match every filter given |
| `pcb_list_footprints` | List the footprints on a board, one short entry each, without their pads |
| `pcb_list_nets` | List a board's nets with how much copper each has |
| `pcb_repair_uuids` | Give items that share a UUID their own |
| `pcb_upgrade_format` | Convert a board saved by KiCad 5 or older to the installed KiCad's format |
| `pcb_place_footprint` | Place a footprint on the PCB |
| `pcb_move_footprint` | Move an existing footprint to a new position |
| `pcb_add_trace` | Add copper trace segments between points |
| `pcb_add_via` | Add a via at a position |
| `pcb_add_zone` | Add a copper zone/pour |
| `pcb_set_board_outline` | Set the board outline, replacing everything drawn on Edge.Cuts, cutouts included |
| `pcb_add_board_cutouts` | Add openings inside the existing board outline (slots, windows, large holes) |
| `pcb_assign_net_to_pad` | Assign a net to a specific pad on a footprint |
| `pcb_add_mounting_hole` | Add a mounting hole footprint (references H1, H2, ...) |
| `pcb_place_footprint_array` | Place an array of identical footprints in a grid or circular pattern |
| `pcb_fill_zones` | Fill all copper zones using KiCad's zone filler and save the board |
| `pcb_set_copper_layers` | Set the copper layer count (2, 4, 6, ...) and mark power-plane layers |
| `pcb_set_zone_net` | Assign a net to an existing copper zone |
| `pcb_flip_footprint` | Flip a footprint to the opposite side of the board |
| `pcb_autoroute` | Route a PCB automatically |
| `pcb_delete_footprint` | Delete a footprint from the PCB by reference or UUID |
| `pcb_delete_footprints` | Delete multiple footprints in a single operation |
| `pcb_delete_traces` | Delete multiple traces, straight or curved, by UUID in a single operation |
| `pcb_delete_vias` | Delete multiple vias by UUID in a single operation |
| `pcb_get_footprint` | Get one footprint in detail, with sizes measured by KiCad |
| `pcb_get_net` | Get a net's pads and copper, and which pads are still unconnected |
| `pcb_get_statistics` | Get a summary of a board: size, layers, and counts of everything on it |
| `pcb_check_placement` | Check where parts are: overlapping courtyards and parts beyond the board edge |
| `pcb_move_footprints` | Move or turn several footprints in a single operation |
| `pcb_set_footprint_flags` | Lock footprints, or mark them "do not populate" or left out of outputs |
| `pcb_add_traces` | Add several traces in a single operation |
| `pcb_add_vias` | Add several vias in a single operation |
| `pcb_add_stitching_vias` | Tie a zone to its net's copper on other layers with a grid of through vias |
| `pcb_add_keepout` | Add a rule area (keepout), for example under an antenna |
| `pcb_update_zone` | Change settings of a copper zone or rule area. What isn't given stays as it is |
| `pcb_delete_zones` | Delete copper zones and rule areas by UUID, with their filled copper |
| `pcb_add_text` | Add text to a silkscreen, fabrication, copper or other layer |
| `pcb_add_graphic` | Draw a shape on a layer without copper, such as silkscreen or fabrication |
| `pcb_delete_graphics` | Delete texts, shapes, dimensions and images by UUID in a single operation |
| `pcb_run_drc` | Run Design Rules Check (DRC) on a PCB using kicad-cli |
| `pcb_export_image` | Draw a PCB as an image, cropped to the board: a file, plus an image to look at |
| `pcb_export_pdf` | Export board layers as a one-page PDF at 1:1 scale, drawn over each other |
| `pcb_export_3d` | Export a 3D model of the PCB with its components |
| `pcb_export_gerbers` | Export Gerber and drill files for manufacturing |
| `pcb_export_manufacturing` | Export all manufacturing files for a fab house in one call |

### Project (10)
| Tool | Description |
|---|---|
| `project_create` | Create a KiCad project: .kicad_pro, an empty schematic and an empty board |
| `project_add_library` | Register a symbol or footprint library in the project's library table |
| `project_delete_net_class` | Delete a net class. Its nets go back to the Default class |
| `project_get_design_rules` | Read the board-wide constraints (KiCad Board Setup > Constraints) |
| `project_apply_fab_preset` | Set the board constraints to a manufacturer's limits, for DRC to check |
| `project_get_custom_rules` | Read the project's custom DRC rules (<project>.kicad_dru) |
| `project_list_net_classes` | List net classes and their net-name patterns from the project file |
| `project_set_net_class` | Create or update a net class and assign nets to it (mm) |
| `project_set_design_rules` | Set board-wide constraints (KiCad Board Setup > Constraints), in mm |
| `project_set_custom_rules` | Write the project's custom DRC rules file (<project>.kicad_dru) |

### Libraries, netlist and parts (10)
| Tool | Description |
|---|---|
| `list_symbols` | Search symbol libraries by name, description and keywords |
| `list_footprints` | Search footprint libraries by name, description and tags |
| `get_symbol_info` | Describe a library symbol (pins, units, fields) without placing it |
| `get_footprint_info` | Describe a library footprint (pads, size, 3D models) without placing it |
| `list_libraries` | List the symbol and footprint libraries available, with any problems |
| `get_netlist` | Extract the netlist from a schematic: which pins are connected |
| `sync_schematic_to_pcb` | Update PCB from schematic, like KiCad's "Update PCB from Schematic" |
| `search_jlcpcb_parts` | Search JLCPCB parts catalog. No authentication needed |
| `get_jlcpcb_part` | Get details for a specific JLCPCB part by LCSC number |
| `list_jlcpcb_categories` | List JLCPCB's part categories, usable as category in search_jlcpcb_parts |

### Good to know

- **Work from schematic to board:** `project_create`, place and connect symbols, `schematic_run_erc`, `sync_schematic_to_pcb`, move the parts (`pcb_check_placement`), `pcb_autoroute`, `pcb_fill_zones`, `pcb_run_drc`, then `pcb_export_manufacturing`.
- **Syncing** works like KiCad's "Update PCB from Schematic": parts are matched by symbol, then by reference, and updated in place. Use `dry_run` to see the changes first. Footprints that aren't in the schematic are only listed, unless `delete_extra` is set.
- **Autorouting** returns "success" only if nothing is left to route, otherwise "incomplete" with the open nets. Results differ from run to run, and Freerouting sometimes leaves a short track with a loose end, which DRC reports as `track_dangling`. Text and graphics drawn in copper are kept clear, unless they have a net or lie on a pad.
- **Fab presets** (`jlcpcb-2layer`, `jlcpcb-4layer`) are limits, not recommended values, as published by JLCPCB on 2026-12-24.
- **BOM part numbers** for JLCPCB come from an `LCSC` field on the symbols.
- **Old boards** can hold items that share a UUID, which edits by UUID refuse to touch. `pcb_repair_uuids` gives them their own; try its `dry_run` first. Boards from KiCad 5 or older have to be converted with `pcb_upgrade_format` before other tools can read them.

## Several clients, and KiCad itself

Each MCP client starts its own server process. Edits lock the design files they change, so several agents, or parallel calls from one, can work on the same project; an edit waits up to `KICAD_MCP_LOCK_TIMEOUT` seconds for another to finish. After updating this code, reconnect every client, because a running server keeps the version it started with.

Close a design in KiCad before editing it with these tools. KiCad doesn't notice changes to a file it has open, and saving there would overwrite them. Edits made while it is open there come back with a warning.

## Running Tests

```bash
pytest -v
```

Tests that need KiCad's libraries or `kicad-cli` are skipped automatically when those aren't installed.

## Architecture

```
src/kicad_mcp/
  server.py, threaded_mcp.py      # the MCP server; tools run in worker threads
  sexp_parser.py                  # lossless S-expression parser and writer
  guard.py, validate.py           # locking, atomic writes, checks on arguments
  schematic.py, wiring.py, ...    # schematics: also autowire, sheets, sheet_items, hierarchy, design_edits
  pcb.py, board_*.py, ...         # boards: also geometry, layout
  board_queries.py, pcbnew_script.py  # questions answered by KiCad's own code
  sync.py, netlist.py, netquery.py    # schematic to board, nets
  routing.py, freerouting.py      # autorouting
  project.py, newproject.py, fab.py   # project settings, new projects, fab limits
  library.py, libtables.py, libinfo.py  # symbol and footprint libraries
  cli.py, checks.py, render.py, bom.py  # kicad-cli and pcbnew, ERC and DRC, images, BOM
  jlcpcb.py                       # JLCPCB parts search (public API)
```

The server works by directly reading and writing KiCad's S-expression files. A custom parser (`sexp_parser.py`) handles lossless round-trip parsing: it preserves quoting, escapes, number spelling, token ordering and structure, and writes files with KiCad 8's own layout, so a file saved by KiCad comes back byte-for-byte identical apart from the elements that were changed. Writes go to a temporary file that is atomically renamed over the original. An edit that changes several files (a new sheet, annotating or renaming across sheets) prepares all of them first, and if one cannot be saved the others get their old content back.

Schematic pin positions and PCB footprint rotation and flipping follow KiCad's own transforms; the test suite checks them against `kicad-cli` netlists and the values `pcbnew` produces.

## License

MIT
