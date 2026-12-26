"""Wrapper for kicad-cli commands (ERC, DRC, exports)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import board_items, bom, checks, netlist
from .guard import BOARD, SCHEMATIC, atomic_write_texts, check_content, check_path, edits
from .sexp_parser import is_old_board, parse, parse_file

# Seconds. Generous, because dense boards take minutes on slow machines; the
# limits only exist so that a hung process does not block the server forever.
CHECK_TIMEOUT = 600
EXPORT_TIMEOUT = 300
EXPORT_3D_TIMEOUT = 900
PCBNEW_TIMEOUT = 300

# Bytes a pcbnew child may allocate: a backstop against KiCad running away on
# a damaged file, far above what large boards need.
PCBNEW_MEMORY = 8 << 30
_SESSION_IMPORT_MEMORY = 2 << 30  # no zone filling there

_pcbnew_python_cache: str | None = None


def _find_pcbnew_python() -> str | None:
    """Find a Python interpreter that has the pcbnew module. Cached after first call."""
    global _pcbnew_python_cache
    if _pcbnew_python_cache is not None:
        return _pcbnew_python_cache

    import sys
    env = {**__import__("os").environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    for python in [sys.executable, "python3.13", "python3.12", "python3"]:
        py = shutil.which(python) if not python.startswith("/") else python
        if not py:
            continue
        try:
            result = subprocess.run(
                [py, "-c", "import pcbnew; print('ok')"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, env=env,
            )
            if result.returncode == 0 and "ok" in result.stdout:
                _pcbnew_python_cache = py
                return py
        except (subprocess.TimeoutExpired, OSError):
            continue
    return None


def dies_with_parent() -> str:
    """Python statements that make the running child end when this process does.

    Without them, killing the server leaves its child working on its own. Only
    Linux can do this.
    """
    return (
        "import os, sys\n"
        "if sys.platform == 'linux':\n"
        "    import ctypes, signal\n"
        "    ctypes.CDLL(None).prctl(1, signal.SIGKILL)\n"  # PR_SET_PDEATHSIG
        f"    if os.getppid() != {os.getpid()}:\n"
        "        os._exit(1)\n"
    )


def _limit_memory(limit: int) -> str:
    """Python statements that make allocations beyond limit bytes fail. Linux only."""
    return (
        "if sys.platform == 'linux':\n"
        "    import resource\n"
        "    _hard = resource.getrlimit(resource.RLIMIT_DATA)[1]\n"
        f"    _soft = {limit} if _hard == resource.RLIM_INFINITY else min({limit}, _hard)\n"
        "    resource.setrlimit(resource.RLIMIT_DATA, (_soft, _hard))\n"
    )


def _run_pcbnew(script: str, timeout: int = 60, memory: int = PCBNEW_MEMORY) -> str:
    """Run a Python script that uses pcbnew, finding the right interpreter.

    Returns stdout. Raises RuntimeError if pcbnew is not available, or the
    script fails, takes too long or needs more than memory bytes.
    Runs headless (DISPLAY unset) to prevent GUI initialization.
    """
    py = _find_pcbnew_python()
    if not py:
        raise RuntimeError(
            "pcbnew Python module not found on any Python interpreter. "
            "Install KiCad 8 or later (it bundles pcbnew with its Python)."
        )
    env = {**__import__("os").environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    try:
        result = subprocess.run(
            [py, "-c", dies_with_parent() + _limit_memory(memory) + script],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"pcbnew script timed out after {timeout} s.") from e
    if result.returncode != 0:
        if "bad_alloc" in result.stderr or "MemoryError" in result.stderr:
            raise RuntimeError(f"pcbnew needed more than {memory / (1 << 30):.3g} GB of memory and "
                               "was stopped. The file may be damaged.")
        raise RuntimeError(f"pcbnew script failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def _find_kicad_cli() -> str | None:
    """Find the kicad-cli executable."""
    return shutil.which("kicad-cli")


def _process_output(result: subprocess.CompletedProcess) -> str:
    """What a failed command said, from both streams, or its exit code if silent."""
    lines = [
        line.strip() for line in f"{result.stderr or ''}\n{result.stdout or ''}".splitlines()
        if line.strip()
    ]
    return "\n".join(lines[-15:]) or f"no output, exit code {result.returncode}"


def _run_kicad_cli(
    args: list[str], input_path: str, action: str, timeout: float = EXPORT_TIMEOUT,
    output_path: str | Path | None = None,
) -> str:
    """Run kicad-cli on input_path and return what it said.

    Raises if the input is missing or not the type of file this command is for
    (sch: schematic, pcb: board), if output_path is a design file, and if
    kicad-cli is missing, fails, times out, or does not write output_path
    (some exporters exit with 0 without having written anything).
    """
    cli = _find_kicad_cli()
    if not cli:
        raise RuntimeError(f"{action} needs kicad-cli, which was not found. Install KiCad 8 or later.")
    check_path(input_path, SCHEMATIC if args[0] == "sch" else BOARD)

    if output_path is not None:
        check_output_path(output_path)
    out = Path(output_path) if output_path is not None else None
    before = _mtime(out)
    try:
        result = subprocess.run(
            [cli, *args, str(input_path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{action} timed out after {timeout:g} s on {input_path}.") from e
    if result.returncode != 0:
        raise RuntimeError(f"{action} failed for {input_path}: {_process_output(result)}")
    if out is not None and (_mtime(out) is None or _mtime(out) == before):
        raise RuntimeError(f"{action} wrote no output to {out}: {_process_output(result)}")
    return f"{result.stdout}\n{result.stderr}"


def check_output_path(path: str | Path) -> None:
    """Refuse to write an export over a design file."""
    if Path(path).suffix.lower().startswith(".kicad_"):
        raise ValueError(f"Refusing to write an export to a KiCad design file: {path}")


def _mtime(path: Path | None) -> int | None:
    return path.stat().st_mtime_ns if path is not None and path.is_file() else None


def _run_check(args: list[str], file_path: str, action: str, timeout: float) -> tuple[dict, str]:
    """Run an ERC/DRC command. Returns (parsed JSON report, what kicad-cli said)."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        said = _run_kicad_cli(
            [*args, "--output", str(report), "--format", "json", "--units", "mm",
             "--severity-all"],
            file_path, action, timeout, output_path=report,
        )
        try:
            return json.loads(report.read_text(encoding="utf-8")), said
        except json.JSONDecodeError as e:
            raise RuntimeError(f"{action} wrote an unreadable report for {file_path}: {e}") from e


def run_erc(file_path: str, timeout: float = CHECK_TIMEOUT) -> list[checks.Violation]:
    """Run ERC on a schematic using kicad-cli. Returns all violations.

    Raises if the schematic cannot be loaded or checked.
    """
    report, _ = _run_check(["sch", "erc"], file_path, "ERC", timeout)
    return checks.parse_erc(report, file_path)


def run_full_drc(file_path: str, timeout: float = CHECK_TIMEOUT) -> list[checks.Violation]:
    """Run DRC without schematic, with every error of a track instead of its first."""
    report, _ = _run_check(["pcb", "drc", "--all-track-errors"], file_path, "DRC", timeout)
    return checks.parse_drc(report)


def run_drc(file_path: str, timeout: float = CHECK_TIMEOUT) -> list[checks.Violation]:
    """Run DRC on a PCB using kicad-cli. Returns all violations."""
    return run_drc_with_parity(file_path, timeout)[0]


def run_drc_with_parity(
    file_path: str, timeout: float = CHECK_TIMEOUT,
) -> tuple[list[checks.Violation], str | None]:
    """Run DRC on a PCB, including the comparison with its schematic.

    Returns (violations, parity_note). parity_note is None when the board was
    compared with the schematic next to it, otherwise the reason it was not.
    Raises if the board cannot be loaded or checked.
    """
    args = ["pcb", "drc"]
    schematic = Path(file_path).with_suffix(".kicad_sch")
    if not schematic.is_file():
        report, _ = _run_check(args, file_path, "DRC", timeout)
        return checks.parse_drc(report), f"no schematic at {schematic}"
    try:
        report, said = _run_check([*args, "--schematic-parity"], file_path, "DRC", timeout)
    except RuntimeError as e:
        if isinstance(e.__cause__, subprocess.TimeoutExpired):
            raise
        # A schematic that does not load fails the whole run. The board can
        # still be checked; if it is the board that is broken this raises.
        report, _ = _run_check(args, file_path, "DRC", timeout)
        return checks.parse_drc(report), f"comparison with {schematic} failed: {e}"
    if "Failed to fetch schematic netlist" in said:  # KiCad 10 goes on without it
        return checks.parse_drc(report), (
            f"comparison with {schematic} failed: KiCad could not read a netlist from it")
    return checks.parse_drc(report), None


FORMATS_3D = {"step": (".step", ".stp"), "vrml": (".wrl", ".vrml"), "glb": (".glb",)}


def export_3d(
    file_path: str, output_path: str, fmt: str = "step", timeout: float = EXPORT_3D_TIMEOUT,
) -> str:
    """Export a 3D model ("step", "vrml" or "glb") using kicad-cli."""
    fmt = fmt.lower()
    if fmt not in FORMATS_3D:
        raise ValueError(f"Unknown 3D format {fmt!r}; use one of: {', '.join(FORMATS_3D)}.")
    suffix = Path(output_path).suffix.lower()
    for other, suffixes in FORMATS_3D.items():
        if other != fmt and suffix in suffixes:
            raise ValueError(f"output_path ends in {suffix} but format is {fmt!r}.")
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    _run_kicad_cli(["pcb", "export", fmt, "--output", str(output_path)], file_path,
                   f"3D export ({fmt})", timeout, output_path)
    return output_path


def board_layers(file_path: str) -> dict[str, str]:
    """Layers enabled on a board: canonical name -> name shown to the user.

    Reads only the layer table at the top of the file, not the whole board.
    """
    text = Path(file_path).read_text(encoding="utf-8")
    start = re.search(r"\(layers\s", text)
    if not start:
        raise ValueError(f"No layer table in {file_path}; is it a .kicad_pcb file?")
    depth, quoted, pos = 0, False, start.start()
    while pos < len(text):
        c = text[pos]
        if quoted:
            if c == "\\":
                pos += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c in "()":
            depth += 1 if c == "(" else -1
            if depth == 0:
                break
        pos += 1
    table = board_items.layer_table(parse(text[start.start():pos + 1]))
    return {entry["name"]: entry["user_name"] or entry["name"] for entry in table}


def resolve_layers(file_path: str, layers: list[str]) -> list[str]:
    """Translate layer names to canonical ones, dropping repeats; see match_layers.

    An unknown name raises, because kicad-cli only prints a warning and
    leaves the layer out.
    """
    return board_items.match_layers(board_layers(file_path), layers)


def fabrication_layers(file_path: str) -> list[str]:
    """The layers a fab needs: all copper, mask, paste, silkscreen and board edge."""
    wanted = {f"{side}.{kind}" for side in "FB" for kind in ("Mask", "Paste", "SilkS")}
    wanted.add("Edge.Cuts")
    return [n for n in board_layers(file_path) if n.endswith(".Cu") or n in wanted]


def export_gerbers(
    file_path: str, output_dir: str, extra_layers: list[str] | None = None,
) -> list[str]:
    """Export Gerber + drill files using kicad-cli.

    Plots the fabrication layers, plus any extra_layers.
    """
    check_path(file_path, BOARD)
    layers = resolve_layers(file_path, fabrication_layers(file_path) + list(extra_layers or ()))

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    before = _dir_snapshot(out)

    _run_kicad_cli(["pcb", "export", "gerbers", "--layers", ",".join(layers),
                    "--output", f"{output_dir}/"], file_path, "Gerber export")
    _run_kicad_cli(["pcb", "export", "drill", "--output", f"{output_dir}/"],
                   file_path, "Drill export")

    # Only report files this run wrote, not leftovers already in the folder
    after = _dir_snapshot(out)
    return sorted(str(out / name) for name, stamp in after.items() if before.get(name) != stamp)


def _dir_snapshot(directory: Path) -> dict[str, int]:
    """Map file name -> modification time (ns) for files directly in directory."""
    return {p.name: p.stat().st_mtime_ns for p in directory.iterdir() if p.is_file()}


def export_position_file(
    file_path: str, output_path: str, fmt: str = "csv", units: str = "mm",
    smd_only: bool = True, exclude_dnp: bool = True,
) -> str:
    """Export component position (pick-and-place) file."""
    args = ["pcb", "export", "pos", "--format", fmt, "--units", units, "--output", output_path]
    if smd_only:
        args.append("--smd-only")
    if exclude_dnp:
        args.append("--exclude-dnp")
    _run_kicad_cli(args, file_path, "Position file export", output_path=output_path)
    return output_path


@edits(BOARD, via_pcbnew=True, must_exist=False)
def export_manufacturing(
    file_path: str,
    output_dir: str,
    fmt: str = "jlcpcb",
    bom_path: str | None = None,
    refill_zones: bool = True,
    exclude_refs: list[str] | None = None,
    schematic_path: str | None = None,
    include_through_hole: bool = False,
    extra_layers: list[str] | None = None,
) -> dict:
    """Export all manufacturing files for a fab house.

    Args:
        file_path: PCB file path.
        output_dir: Output directory.
        fmt: "jlcpcb", "pcbway", or "raw" (Gerbers + drill + positions only).
        bom_path: Optional BOM CSV; replaces the BOM made from the schematic.
        refill_zones: Refill copper zones (saving the board) before plotting,
            so pours in the Gerbers match the current layout.
        exclude_refs: Designators to leave out of the CPL and BOM (e.g. bare
            wire pads or parts you will hand-solder).
        schematic_path: Schematic to make the BOM from. Default: the one with
            the board's name next to the board.
        include_through_hole: Also list through-hole parts in the CPL.
        extra_layers: Layers to plot in addition to the fabrication layers.

    The BOM only lists designators that are in the CPL, so the fab is never
    asked to place a part it has no coordinates for. Parts the schematic marks
    DNP or excluded from the BOM are left out of the CPL too.
    """
    import zipfile

    if fmt not in ("raw", *bom.FAB_FORMATS):
        raise ValueError(f"Unknown format {fmt!r}; use 'jlcpcb', 'pcbway' or 'raw'.")
    check_path(file_path, BOARD)

    # Read the BOM first: a bad BOM should not leave half an export behind
    parts: list[bom.Part] = []
    warnings: list[str] = []
    if fmt != "raw":
        source = schematic_path or str(Path(file_path).with_suffix(".kicad_sch"))
        if bom_path:
            parts = bom.read_csv(bom_path)
        elif schematic_path or Path(source).is_file():
            parts = schematic_parts(source)
        else:
            warnings.append(f"The BOM is empty: no bom_path given and no schematic at {source}.")

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    # 1. Export Gerbers + drill (from freshly filled zones)
    if refill_zones:
        fill_zones(file_path)
    gerber_files = export_gerbers(file_path, output_dir, extra_layers)

    # 2. Export position file
    pos_path = str(out / "positions.csv")
    export_position_file(file_path, pos_path, fmt="csv", units="mm",
                         smd_only=not include_through_hole)

    generated_files = [f for f in gerber_files if Path(f).name != "manufacturing.zip"]
    generated_files.append(pos_path)

    if fmt == "raw":
        return {"files": generated_files, "zip_path": None}

    # 3. CPL (Component Placement List) and BOM
    not_fitted = {ref for part in parts if not part.fitted for ref in part.refs}
    cpl_path = str(out / f"cpl-{fmt}.csv")
    placed = _generate_cpl(pos_path, cpl_path, fmt, set(exclude_refs or ()) | not_fitted)
    bom_out_path = str(out / f"bom-{fmt}.csv")
    bom_report = bom.write_fab_bom(parts, bom_out_path, fmt, placed)
    generated_files += [cpl_path, bom_out_path]

    # 4. Zip this run's files (each once, never a previous zip)
    zip_path = out / "manufacturing.zip"
    to_zip = [f for f in dict.fromkeys(generated_files) if Path(f).resolve() != zip_path.resolve()]
    tmp_zip = out / ".manufacturing.zip.tmp"
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for fpath in to_zip:
            zf.write(fpath, Path(fpath).name)
    tmp_zip.replace(zip_path)

    return {
        "files": to_zip + [str(zip_path)], "zip_path": str(zip_path),
        **bom_report,
        "not_fitted": sorted(not_fitted, key=netlist.natural_key),
        "warnings": warnings,
    }


def _generate_cpl(
    pos_csv_path: str, output_path: str, fmt: str, exclude: set[str] | None = None,
) -> set[str]:
    """Generate a fab-specific CPL (Component Placement List) file.

    KiCad's position CSV has columns: Ref, Val, Package, PosX, PosY, Rot, Side
    Output columns: Designator, Mid X, Mid Y, Rotation, Layer

    Coordinates are passed through unchanged: kicad-cli already writes the
    position file in the Gerber frame (Y up, so boards drawn below the
    origin get negative Y), which is what the fab matches against.
    - Rotation: raw KiCad value, no correction (JLCPCB preview handles alignment)
    - Units: mm suffix on coordinates
    """
    import csv

    rows: list[dict] = []
    with open(pos_csv_path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ref = row["Ref"].strip()
            if exclude and ref in exclude:
                continue
            rows.append({
                "Designator": ref,
                "Mid X": f"{float(row['PosX'])}mm",
                "Mid Y": f"{float(row['PosY'])}mm",
                "Rotation": row["Rot"].strip(),
                "Layer": "Top" if row["Side"].strip().lower() == "top" else "Bottom",
            })

    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
        writer.writeheader()
        writer.writerows(rows)
    return {r["Designator"] for r in rows}


def load_netlist(schematic_path: str) -> netlist.Netlist:
    """Export a schematic's netlist with kicad-cli and parse it."""
    with tempfile.TemporaryDirectory() as tmp:
        xml_path = str(Path(tmp) / "netlist.xml")
        export_netlist(schematic_path, xml_path, fmt="kicadxml")
        return netlist.parse_xml(xml_path)


def schematic_parts(schematic_path: str) -> list[bom.Part]:
    """All parts of a schematic (whole hierarchy), one bom.Part per designator."""
    return bom.from_components(load_netlist(schematic_path).components)


def export_netlist(
    schematic_path: str, output_path: str, fmt: str = "kicadsexpr"
) -> str:
    """Export netlist from schematic using kicad-cli.

    Args:
        fmt: Netlist format, "kicadsexpr" (default) or "kicadxml".
    """
    _run_kicad_cli(["sch", "export", "netlist", "--format", fmt, "--output", output_path],
                   schematic_path, "Netlist export", output_path=output_path)
    return output_path


def export_dsn(file_path: str, output_path: str) -> str:
    """Export PCB to Specctra DSN format for autorouting, using pcbnew.

    Raises RuntimeError if KiCad can't export the board, e.g. because two
    footprints have the same reference.
    """
    _run_pcbnew(
        "import pcbnew\n"
        f"board = pcbnew.LoadBoard({str(file_path)!r})\n"
        f"if not pcbnew.ExportSpecctraDSN(board, {str(output_path)!r}):\n"
        "    raise SystemExit('KiCad could not export the board as Specctra DSN. Every '\n"
        "                     'footprint needs a reference that no other footprint has.')\n",
        timeout=PCBNEW_TIMEOUT,
    )
    return output_path


def _edit_with_pcbnew(
    file_path: str, statements: str, timeout: int, memory: int = PCBNEW_MEMORY,
) -> str:
    """Run statements on `board`, loaded from file_path, and save it. Returns stdout.

    pcbnew writes files in place, so it saves to a temporary folder and only
    a complete file replaces the board. A child that outlives this process
    can't touch the design either.
    """
    path = Path(file_path)
    project = path.with_suffix(".kicad_pro")
    text = path.read_text(encoding="utf-8")
    # Boards from KiCad 5 hold net classes that now belong in the project file
    with_project = "(net_class " in text
    with tempfile.TemporaryDirectory(prefix="kicad_mcp_") as tmp:
        saved = Path(tmp) / path.name
        out = _run_pcbnew(
            "import pcbnew\n"
            f"board = pcbnew.LoadBoard({str(file_path)!r})\n"
            f"{statements.rstrip()}\n"
            f"if not pcbnew.SaveBoard({str(saved)!r}, board, {not with_project}):\n"
            "    raise SystemExit('KiCad could not save the board')\n",
            timeout=timeout, memory=memory,
        )
        if not saved.is_file():
            raise RuntimeError(f"pcbnew did not save {path.name}; the board was not changed.")
        saved_project = saved.with_suffix(".kicad_pro")
        results = {path: saved}
        if with_project and saved_project.is_file():
            results = {project: saved_project, path: saved}
        atomic_write_texts((p, new.read_text(encoding="utf-8")) for p, new in results.items())
    return out


@edits(BOARD, via_pcbnew=True)
def upgrade_board(file_path: str) -> dict:
    """Convert a board of KiCad 5 or older to the installed KiCad's format, using pcbnew."""
    root = parse_file(file_path)
    check_content(file_path, root.tag)
    version = str(root.find_value("version"))
    footprints = len(root.find_all("module")) + len(root.find_all("footprint"))
    result = {"converted": False, "from_version": version, "to_version": version,
              "footprints": footprints}
    if not is_old_board(root):
        return result
    _edit_with_pcbnew(file_path, "", timeout=PCBNEW_TIMEOUT)
    new = parse_file(file_path)
    return {"converted": True, "from_version": version,
            "to_version": str(new.find_value("version")),
            "footprints": len(new.find_all("footprint"))}


@edits(BOARD, via_pcbnew=True)
def fill_zones(file_path: str) -> dict:
    """Fill all copper zones with pcbnew's zone filler and save the board.

    Zone fills are stored in the board file; Gerber export and DRC use the
    stored fill, so boards edited outside the GUI must be refilled first.
    """
    out = _edit_with_pcbnew(
        file_path,
        "zones = board.Zones()\n"
        "pcbnew.ZONE_FILLER(board).Fill(zones)\n"
        "print('zones', sum(not zone.GetIsRuleArea() for zone in zones))\n",
        timeout=PCBNEW_TIMEOUT,
    )
    count = next((int(line.split()[1]) for line in out.splitlines() if line.startswith("zones ")), 0)
    return {"filled_zones": count}


@edits(BOARD, via_pcbnew=True)
def set_copper_layers(file_path: str, count: int, power_layers: list[str] | None = None) -> dict:
    """Set the board's copper layer count and mark inner layers as power planes.

    Uses pcbnew so KiCad writes the layer table and stackup itself. Layers in
    power_layers (e.g. ["In1.Cu"]) get type "power": the Specctra export marks
    them as planes, so Freerouting keeps signals off them but lets vias pass.
    """
    if count < 2 or count % 2:
        raise ValueError("count must be an even number >= 2")
    power_layers = power_layers or []
    out = _edit_with_pcbnew(
        file_path,
        f"board.SetCopperLayerCount({count})\n"
        f"for name in {power_layers!r}:\n"
        "    lid = board.GetLayerID(name)\n"
        "    if lid < 0 or not board.IsLayerEnabled(lid):\n"
        "        raise SystemExit('unknown or disabled layer ' + name)\n"
        "    board.SetLayerType(lid, pcbnew.LT_POWER)\n"
        "print('layers', board.GetCopperLayerCount())\n",
        timeout=PCBNEW_TIMEOUT,
    )
    layers = next((int(line.split()[1]) for line in out.splitlines() if line.startswith("layers ")), 0)
    return {"copper_layers": layers, "power_layers": power_layers}


_SES_STRING_QUOTE_RE = re.compile(r"\(\s*string_quote\s+\S\s*\)")
_SES_TOKEN_RE = re.compile(r"\(\s*([^\s()]*)|\)")


def _check_session(ses_path: str) -> None:
    """Raise RuntimeError unless a Specctra session file is complete.

    KiCad 8 must never see one that is cut off: it reads the session's name up
    to the next "(", and at the end of the file goes on for ever, using up
    all memory.
    """
    def damaged(why: str) -> RuntimeError:
        return RuntimeError(f"{ses_path} is not a complete Specctra session file: {why}.")

    try:
        text = Path(ses_path).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise RuntimeError(f"Can't read the routed session file: {e}") from e
    # Parentheses in names don't count; Specctra strings end on their line
    text = re.sub(r'"[^"\n]*"', "name", _SES_STRING_QUOTE_RE.sub("", text))
    if '"' in text:
        raise damaged("a quoted name has no end")
    open_tags: list[str] = []
    sections: set[tuple[str, ...]] = set()
    end = 0
    for token in _SES_TOKEN_RE.finditer(text):
        if token[1] is None:
            if not open_tags:
                raise damaged("it has too many closing parentheses")
            open_tags.pop()
        else:
            if not open_tags and sections:
                raise damaged("something follows the session")
            open_tags.append(token[1])
            sections.add(tuple(open_tags[:3]))
        end = token.end()
    if open_tags:
        raise damaged("it is cut off")
    if ("session",) not in sections or text[:text.find("(")].strip() or text[end:].strip():
        raise damaged("it is not one (session ...) list")
    if ("session", "routes", "library_out") not in sections:
        raise damaged("it has no routes")


def import_ses(pcb_path: str, ses_path: str) -> str:
    """Import a Specctra session (routed tracks and vias) into a board, using pcbnew.

    KiCad replaces all tracks and vias that aren't locked by those in the
    session. Raises RuntimeError if the session is incomplete or can't be read.
    """
    _check_session(ses_path)
    _edit_with_pcbnew(
        pcb_path,
        f"if not pcbnew.ImportSpecctraSES(board, {str(ses_path)!r}):\n"
        "    raise SystemExit('KiCad could not read the routed session file')\n",
        timeout=PCBNEW_TIMEOUT, memory=_SESSION_IMPORT_MEMORY,
    )
    return pcb_path


_MOVED = ("run_freerouting", "_get_freerouting_jar")


def __getattr__(name: str) -> Any:
    """Keep functions that moved to the freerouting module importable from here."""
    if name in _MOVED:
        from . import freerouting

        return getattr(freerouting, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
