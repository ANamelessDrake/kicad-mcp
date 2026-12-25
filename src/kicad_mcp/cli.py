"""Wrapper for kicad-cli commands (ERC, DRC, exports)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from . import bom, checks, netlist
from .guard import BOARD, SCHEMATIC, check_path, edits
from .sexp_parser import SexpList, parse

# Seconds. Generous, because dense boards take minutes on slow machines; the
# limits only exist so that a hung process does not block the server forever.
CHECK_TIMEOUT = 600
EXPORT_TIMEOUT = 300
EXPORT_3D_TIMEOUT = 900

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


def _run_pcbnew(script: str, timeout: int = 60) -> str:
    """Run a Python script that uses pcbnew, finding the right interpreter.

    Returns stdout. Raises RuntimeError if pcbnew is not available.
    Runs headless (DISPLAY unset) to prevent GUI initialization.
    """
    py = _find_pcbnew_python()
    if not py:
        raise RuntimeError(
            "pcbnew Python module not found on any Python interpreter. "
            "Install KiCad 8 (it bundles pcbnew with its Python)."
        )
    env = {**__import__("os").environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    try:
        result = subprocess.run(
            [py, "-c", script],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"pcbnew script timed out after {timeout} s.") from e
    if result.returncode != 0:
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
    """Run kicad-cli on input_path and return its stdout.

    Raises if the input is missing or not the type of file this command is for
    (sch: schematic, pcb: board), if output_path is a design file, and if
    kicad-cli is missing, fails, times out, or does not write output_path
    (some exporters exit with 0 without having written anything).
    """
    cli = _find_kicad_cli()
    if not cli:
        raise RuntimeError(f"{action} needs kicad-cli, which was not found. Install KiCad 8.")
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
    return result.stdout


def check_output_path(path: str | Path) -> None:
    """Refuse to write an export over a design file."""
    if Path(path).suffix.lower().startswith(".kicad_"):
        raise ValueError(f"Refusing to write an export to a KiCad design file: {path}")


def _mtime(path: Path | None) -> int | None:
    return path.stat().st_mtime_ns if path is not None and path.is_file() else None


def _run_check(args: list[str], file_path: str, action: str, timeout: float) -> tuple[dict, str]:
    """Run an ERC/DRC command. Returns (parsed JSON report, stdout)."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        stdout = _run_kicad_cli(
            [*args, "--output", str(report), "--format", "json", "--units", "mm",
             "--severity-all"],
            file_path, action, timeout, output_path=report,
        )
        try:
            return json.loads(report.read_text(encoding="utf-8")), stdout
        except json.JSONDecodeError as e:
            raise RuntimeError(f"{action} wrote an unreadable report for {file_path}: {e}") from e


def run_erc(file_path: str, timeout: float = CHECK_TIMEOUT) -> list[checks.Violation]:
    """Run ERC on a schematic using kicad-cli. Returns all violations.

    Raises if the schematic cannot be loaded or checked.
    """
    report, _ = _run_check(["sch", "erc"], file_path, "ERC", timeout)
    return checks.parse_erc(report, file_path)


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
        report, _ = _run_check([*args, "--schematic-parity"], file_path, "DRC", timeout)
    except RuntimeError as e:
        if isinstance(e.__cause__, subprocess.TimeoutExpired):
            raise
        # A schematic that does not load fails the whole run. The board can
        # still be checked; if it is the board that is broken this raises.
        report, _ = _run_check(args, file_path, "DRC", timeout)
        return checks.parse_drc(report), f"comparison with {schematic} failed: {e}"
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
    layers = {}
    for node in parse(text[start.start():pos + 1]).children:
        if isinstance(node, SexpList) and len(node.children) >= 3:
            name = str(node.children[1])
            layers[name] = str(node.children[3]) if len(node.children) > 3 else name
    return layers


# KiCad's file format abbreviates these; its UI and kicad-cli also use the long form
_LONG_LAYER_NAMES = {
    "F.Silkscreen": "F.SilkS", "B.Silkscreen": "B.SilkS",
    "F.Courtyard": "F.CrtYd", "B.Courtyard": "B.CrtYd",
    "F.Adhesive": "F.Adhes", "B.Adhesive": "B.Adhes",
    "User.Drawings": "Dwgs.User", "User.Comments": "Cmts.User",
    "User.Eco1": "Eco1.User", "User.Eco2": "Eco2.User",
}


def resolve_layers(file_path: str, layers: list[str]) -> list[str]:
    """Translate layer names to KiCad's canonical ones, dropping repeats.

    Accepts canonical names, KiCad's long names (F.Silkscreen) and names the
    user gave the layers of this board. Raises ValueError for anything else:
    kicad-cli only prints a warning and leaves the layer out.
    """
    enabled = board_layers(file_path)
    by_user_name = {user: name for name, user in enabled.items()}
    resolved = []
    for layer in layers:
        name = next((n for n in (layer, _LONG_LAYER_NAMES.get(layer), by_user_name.get(layer))
                     if n in enabled), None)
        if name is None:
            raise ValueError(
                f"Layer {layer!r} is not enabled on this board. Available: {', '.join(enabled)}")
        resolved.append(name)
    return list(dict.fromkeys(resolved))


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


def _get_freerouting_jar() -> str:
    """Find or download the Freerouting JAR. Returns path to the JAR."""
    import os
    import urllib.request

    # Check env var first
    jar_path = os.environ.get("FREEROUTING_JAR")
    if jar_path and Path(jar_path).exists():
        return jar_path

    # Check cache
    cache_dir = Path.home() / ".cache" / "kicad-mcp"
    cached_jar = cache_dir / "freerouting.jar"
    if cached_jar.exists():
        return str(cached_jar)

    # Download from GitHub releases
    release_url = "https://api.github.com/repos/freerouting/freerouting/releases/latest"
    try:
        req = urllib.request.Request(release_url, headers={"User-Agent": "kicad-mcp/0.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            release = json.loads(resp.read().decode())

        jar_url = None
        for asset in release.get("assets", []):
            name = asset.get("name", "")
            if name.endswith(".jar") and "freerouting" in name.lower():
                jar_url = asset["browser_download_url"]
                break

        if not jar_url:
            raise RuntimeError(
                "Could not find Freerouting JAR in latest release. "
                "Download manually from https://github.com/freerouting/freerouting/releases "
                "and set FREEROUTING_JAR env var."
            )

        cache_dir.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(jar_url, headers={"User-Agent": "kicad-mcp/0.1"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            cached_jar.write_bytes(resp.read())

        return str(cached_jar)
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(
            f"Failed to download Freerouting: {e}. "
            "Download manually from https://github.com/freerouting/freerouting/releases "
            "and set FREEROUTING_JAR env var."
        ) from e


def export_dsn(file_path: str, output_path: str) -> str:
    """Export PCB to Specctra DSN format for autorouting.

    Uses pcbnew via subprocess (auto-detects the Python that has pcbnew).
    """
    _run_pcbnew(
        f"import pcbnew; "
        f"board = pcbnew.LoadBoard({file_path!r}); "
        f"pcbnew.ExportSpecctraDSN(board, {output_path!r}); "
        f"print('ok')"
    )
    return output_path


@edits(BOARD, via_pcbnew=True)
def fill_zones(file_path: str) -> dict:
    """Fill all copper zones with pcbnew's zone filler and save the board.

    Zone fills are stored in the board file; Gerber export and DRC use the
    stored fill, so boards edited outside the GUI must be refilled first.
    """
    out = _run_pcbnew(
        f"import pcbnew; "
        f"board = pcbnew.LoadBoard({file_path!r}); "
        f"zones = board.Zones(); "
        f"pcbnew.ZONE_FILLER(board).Fill(zones); "
        f"board.Save({file_path!r}); "
        f"print('zones', len(zones))",
        timeout=300,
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
    out = _run_pcbnew(
        "import pcbnew\n"
        f"board = pcbnew.LoadBoard({file_path!r})\n"
        f"board.SetCopperLayerCount({count})\n"
        f"for name in {power_layers!r}:\n"
        "    lid = board.GetLayerID(name)\n"
        "    if lid < 0 or not board.IsLayerEnabled(lid):\n"
        "        raise SystemExit('unknown or disabled layer ' + name)\n"
        "    board.SetLayerType(lid, pcbnew.LT_POWER)\n"
        f"board.Save({file_path!r})\n"
        "print('layers', board.GetCopperLayerCount())\n",
    )
    layers = next((int(line.split()[1]) for line in out.splitlines() if line.startswith("layers ")), 0)
    return {"copper_layers": layers, "power_layers": power_layers}


def import_ses(pcb_path: str, ses_path: str) -> str:
    """Import Specctra SES (routed session) back into PCB.

    Uses pcbnew via subprocess (auto-detects the Python that has pcbnew).
    """
    _run_pcbnew(
        f"import pcbnew; "
        f"board = pcbnew.LoadBoard({pcb_path!r}); "
        f"pcbnew.ImportSpecctraSES(board, {ses_path!r}); "
        f"board.Save({pcb_path!r}); "
        f"print('ok')"
    )
    return pcb_path


def run_freerouting(
    dsn_path: str,
    output_ses_path: str,
    freerouting_jar: str | None = None,
    timeout: int = 300,
    max_passes: int = 20,
    ignore_net_classes: list[str] | None = None,
) -> str:
    """Run the Freerouting autorouter on a DSN file.

    ignore_net_classes: net classes to leave unrouted, e.g. a GND class that
    copper pours and stitching vias will connect.
    """
    java = shutil.which("java")
    if not java:
        raise RuntimeError(
            "Java not found. Freerouting requires a Java runtime. "
            "Install Java (e.g., 'sudo dnf install java-latest-openjdk' or "
            "'sudo apt install default-jre')."
        )

    jar_path = freerouting_jar or _get_freerouting_jar()

    cmd = [
        java, "-jar", jar_path,
        "-de", dsn_path,
        "-do", output_ses_path,
        "-mp", str(max_passes),
        # 2.x ignores -mp and opens a window unless these are given
        f"--router.max_passes={max_passes}",
        "--gui.enabled=false",
    ]
    if ignore_net_classes:
        cmd += ["-inc", ",".join(ignore_net_classes)]

    env = {**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
    if result.returncode != 0:
        output = result.stderr.strip() or result.stdout.strip()
        if "UnsupportedClassVersionError" in output:
            raise RuntimeError(
                f"{jar_path} needs a newer Java than the one installed. Install a newer "
                "JDK or use an older Freerouting release (2.1.0 runs on Java 21) via "
                "freerouting_jar or the FREEROUTING_JAR env var."
            )
        raise RuntimeError(f"Freerouting failed: {output}")

    if not Path(output_ses_path).exists():
        raise RuntimeError("Freerouting completed but no SES output was generated.")

    return output_ses_path
