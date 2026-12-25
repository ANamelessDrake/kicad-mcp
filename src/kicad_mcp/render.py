"""Images and PDFs of boards and schematics: plot with kicad-cli, crop, rasterize."""

from __future__ import annotations

import itertools
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from . import cli, pcb
from .sexp_parser import SexpList, parse_file

# KiCad's default editor background; its layer colors are chosen for it
DARK_BACKGROUND = "#001023"
BOARD_IMAGE_LAYERS = ("B.Cu", "F.Cu", "F.SilkS", "Edge.Cuts")  # last is on top
MAX_FILE_PX = 8000     # longest side of a PNG file, whatever the dpi
# ImageMagick needs about 28 bytes per pixel, so this keeps it near 450 MB
MAX_FILE_AREA_PX = 16_000_000
PREVIEW_PX = 1568      # longest side of an image returned to the model
MAX_PREVIEW_BYTES = 3_500_000
MIN_DPI, MAX_DPI = 10, 2400

_SVG_SIZE = re.compile(
    r'width="([\d.]+)mm" height="([\d.]+)mm" '
    r'viewBox="(-?[\d.]+) (-?[\d.]+) ([\d.]+) ([\d.]+)"')

Box = tuple[float, float, float, float]  # x1, y1, x2, y2 in mm


# ── SVG to PNG ──────────────────────────────────────────────────────────────


def find_converter() -> tuple[str, str] | None:
    """(kind, path) of an installed program that can turn SVG into PNG."""
    names = ["rsvg-convert", "magick", "inkscape"]
    if os.name != "nt":  # on Windows "convert" is a disk tool
        names.append("convert")
    for name in names:
        path = shutil.which(name)
        if path:
            return ("magick" if name == "convert" else name), path
    return None


def _converter_command(
    kind: str, exe: str, svg: str, png: str, dpi: float, background: str,
) -> list[str]:
    if kind == "rsvg-convert":
        return [exe, "--dpi-x", f"{dpi:.3f}", "--dpi-y", f"{dpi:.3f}",
                "--background-color", background, "--unlimited", "--output", png, svg]
    if kind == "inkscape":
        return [exe, "--export-type=png", f"--export-filename={png}", f"--export-dpi={dpi:.3f}",
                f"--export-background={background}", "--export-background-opacity=1", svg]
    return [exe, "-limit", "thread", "4", "-background", background, "-density", f"{dpi:.3f}", svg,
            "-alpha", "remove", "-alpha", "off", f"PNG24:{png}"]


def _png_size(path: str | Path) -> tuple[int, int]:
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"SVG to PNG conversion did not produce a PNG: {path}")
    return struct.unpack(">II", head[16:24])


def svg_to_png(svg_path: str, png_path: str, dpi: float, background: str = "#FFFFFF",
               max_px: int = MAX_FILE_PX) -> dict:
    """Rasterize an SVG, at a lower dpi if it would get too large.

    The limits are max_px for the longest side and MAX_FILE_AREA_PX in total.

    Returns {dpi, width_px, height_px} as actually used.
    Raises RuntimeError if no converter is installed or it fails.
    """
    converter = find_converter()
    if not converter:
        raise RuntimeError(
            "PNG output needs an SVG converter: install librsvg (rsvg-convert), "
            "ImageMagick (magick) or Inkscape. SVG output works without one.")
    x1, y1, x2, y2 = _svg_box(Path(svg_path).read_text(encoding="utf-8"))
    width_in, height_in = (x2 - x1) / 25.4, (y2 - y1) / 25.4
    dpi = min(dpi, max_px / max(width_in, height_in),
              math.sqrt(MAX_FILE_AREA_PX / (width_in * height_in)))
    Path(png_path).unlink(missing_ok=True)
    cmd = _converter_command(*converter, svg_path, png_path, dpi, background)
    try:
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors="replace", timeout=cli.EXPORT_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{converter[0]} timed out converting {svg_path} to PNG.") from e
    if result.returncode != 0 or not Path(png_path).is_file():
        raise RuntimeError(
            f"{converter[0]} could not convert {svg_path}: {cli._process_output(result)}")
    width, height = _png_size(png_path)
    return {"dpi": round(dpi, 1), "width_px": width, "height_px": height}


def _preview(svg_path: str, background: str) -> bytes:
    """PNG bytes sized for a model to look at, whatever size the drawing is."""
    max_px = PREVIEW_PX
    with tempfile.TemporaryDirectory() as tmp:
        png = str(Path(tmp) / "preview.png")
        while True:
            svg_to_png(svg_path, png, math.inf, background, max_px)
            data = Path(png).read_bytes()
            if len(data) <= MAX_PREVIEW_BYTES or max_px < 500:
                return data
            max_px = int(max_px * 0.75)


# ── SVG cropping ────────────────────────────────────────────────────────────


def _svg_box(svg: str) -> Box:
    m = _SVG_SIZE.search(svg)
    if not m:
        raise RuntimeError("Unexpected SVG from kicad-cli: no size in mm found.")
    x, y, w, h = (float(v) for v in m.groups()[2:])
    return x, y, x + w, y + h


def _crop_svg(svg: str, box: Box, mirror: bool = False) -> str:
    """Show only box (mm, page coordinates), optionally mirrored left to right."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    svg = _SVG_SIZE.sub(
        f'width="{w:.4f}mm" height="{h:.4f}mm" viewBox="{x1:.4f} {y1:.4f} {w:.4f} {h:.4f}"',
        svg, count=1)
    if mirror:
        start, end = _svg_body(svg)
        svg = (f'{svg[:start]}<g transform="translate({x1 + x2:.4f} 0) scale(-1 1)">'
               f"{svg[start:end]}</g>{svg[end:]}")
    return svg


def _check_region(region: list[float]) -> Box:
    if len(region) != 4:
        raise ValueError("region must be [x1, y1, x2, y2] in mm.")
    x1, x2 = sorted((float(region[0]), float(region[2])))
    y1, y2 = sorted((float(region[1]), float(region[3])))
    if x2 - x1 < 0.1 or y2 - y1 < 0.1:
        raise ValueError("region must be at least 0.1 mm wide and high.")
    return x1, y1, x2, y2


def _arc_points(start, mid, end) -> list[tuple[float, float]]:
    """Points that span the bounding box of the arc through three points."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [start, mid, end]
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ox = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    oy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    r = math.hypot(ax - ox, ay - oy)
    turn = 2 * math.pi
    first, middle, last = (math.atan2(y - oy, x - ox) for x, y in (start, mid, end))
    if (middle - first) % turn > (last - first) % turn:
        first, last = last, first  # clockwise: walk it from the other end
    sweep = (last - first) % turn
    return [start, end] + [
        (ox + r * math.cos(a), oy + r * math.sin(a))
        for a in (0, math.pi / 2, math.pi, -math.pi / 2) if (a - first) % turn <= sweep
    ]


def _shape_points(shape: SexpList) -> list[tuple[float, float]]:
    """Points that span the bounding box of a gr_*/fp_* shape."""
    kind = str(shape.tag).split("_")[-1]
    at = {tag: pcb._xy(shape.find(tag)) for tag in ("start", "mid", "end", "center")}
    if kind == "circle" and at["center"] and at["end"]:
        (x, y), (ex, ey) = at["center"], at["end"]
        r = math.hypot(ex - x, ey - y)
        return [(x - r, y - r), (x + r, y - r), (x + r, y + r), (x - r, y + r)]
    if kind == "arc" and at["start"] and at["mid"] and at["end"]:
        return _arc_points(at["start"], at["mid"], at["end"])
    if kind == "rect" and at["start"] and at["end"]:
        (x1, y1), (x2, y2) = at["start"], at["end"]
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    pts = shape.find("pts")
    points = [pcb._xy(p) for p in pts.find_all("xy")] if pts else [at["start"], at["end"]]
    return [p for p in points if p]


def board_box(file_path: str) -> Box | None:
    """Bounding box (mm) of everything on Edge.Cuts, or None without an outline."""
    points: list[tuple[float, float]] = []
    for node in parse_file(file_path).children:
        if not isinstance(node, SexpList):
            continue
        if node.tag == "footprint":
            at = node.find("at")
            fx, fy = pcb._xy(at) or (0.0, 0.0)
            angle = pcb._at_angle(at) if at else 0.0
            for shape in node.children:
                if isinstance(shape, SexpList) and pcb._on_edge_cuts(shape):
                    for x, y in _shape_points(shape):
                        dx, dy = pcb._rotate_local(x, y, angle)
                        points.append((fx + dx, fy + dy))
        elif pcb._on_edge_cuts(node):
            points += _shape_points(node)
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


# ── Boards ──────────────────────────────────────────────────────────────────


def _image_format(output_path: str) -> str:
    fmt = Path(output_path).suffix.lower().lstrip(".") or "svg"
    if fmt not in ("svg", "png"):
        raise ValueError(f"output_path must end in .svg or .png, not .{fmt}.")
    return fmt


def _check_dpi(dpi: float) -> None:
    if not MIN_DPI <= dpi <= MAX_DPI:
        raise ValueError(f"dpi must be between {MIN_DPI} and {MAX_DPI}.")


def _finish(svg: str, output_path: Path, dpi: float, background: str,
            preview: bool) -> tuple[dict, bytes | None]:
    """Write svg as output_path (.svg or .png). Returns (info, preview PNG or None)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    x1, y1, x2, y2 = _svg_box(svg)
    info: dict = {"output_path": str(output_path), "region_mm": [
        round(v, 3) for v in (x1, y1, x2, y2)]}
    with tempfile.TemporaryDirectory() as tmp:
        plot = Path(tmp) / "plot.svg"
        plot.write_text(svg, encoding="utf-8")
        if output_path.suffix.lower() == ".png":
            info |= svg_to_png(str(plot), str(output_path), dpi, background)
        else:
            shutil.copyfile(plot, output_path)
            if preview and not find_converter():
                info["preview"] = ("unavailable: install librsvg (rsvg-convert), "
                                   "ImageMagick or Inkscape")
                preview = False
        return info, _preview(str(plot), background) if preview else None


def _svg_body(svg: str) -> tuple[int, int]:
    """Start and end index of what is inside the <svg> element."""
    return svg.index(">", svg.index("<svg")) + 1, svg.rindex("</svg>")


def _plot_board(file_path: str, layers: list[str], page_mode: str) -> str:
    """SVG of the given layers, really drawn in the given order.

    kicad-cli draws copper after everything else whatever the order asked for,
    which hides the silkscreen under pours. So plot each run of copper and of
    other layers by itself, and stack the drawings.
    """
    runs = [list(run) for _, run in itertools.groupby(layers, lambda n: n.endswith(".Cu"))]
    combined = ""
    with tempfile.TemporaryDirectory() as tmp:
        for i, run in enumerate(runs):
            plot = Path(tmp) / f"{i}.svg"
            cli._run_kicad_cli(
                ["pcb", "export", "svg", "--layers", ",".join(run), "--exclude-drawing-sheet",
                 "--page-size-mode", page_mode, "--output", str(plot)],
                file_path, "Board image export", output_path=plot)
            svg = plot.read_text(encoding="utf-8")
            if not combined:
                combined = svg
                continue
            start, end = _svg_body(svg)
            _, insert_at = _svg_body(combined)
            combined = combined[:insert_at] + svg[start:end] + combined[insert_at:]
    return combined


def board_image(
    file_path: str, output_path: str, layers: list[str] | None = None, dpi: float = 300,
    region: list[float] | None = None, margin: float = 5, mirror: bool = False,
    background: str = DARK_BACKGROUND, preview: bool = True,
) -> tuple[dict, bytes | None]:
    """Plot board layers, cropped to the board, as an SVG or PNG file.

    Returns (info, png): png is a preview image for a model, or None.
    """
    _image_format(output_path)
    _check_dpi(dpi)
    if not Path(file_path).is_file():
        raise FileNotFoundError(f"File not found: {file_path}")
    names = (cli.resolve_layers(file_path, layers) if layers
             else [n for n in BOARD_IMAGE_LAYERS if n in cli.board_layers(file_path)])
    box = _check_region(region) if region else None
    if box is None:
        outline = board_box(file_path)
        if outline:
            box = (outline[0] - margin, outline[1] - margin,
                   outline[2] + margin, outline[3] + margin)

    # Mode 1 keeps board coordinates; 2 fits all items, for boards with no outline
    svg = _plot_board(file_path, names, "1" if box else "2")
    if box or mirror:
        svg = _crop_svg(svg, box or _svg_box(svg), mirror)
    info, png = _finish(svg, Path(output_path), dpi, background, preview)
    if box is None:
        del info["region_mm"]  # not in board coordinates
    return {**info, "layers": names}, png


def board_pdf(file_path: str, output_path: str, layers: list[str] | None = None) -> dict:
    """Plot board layers on top of each other on one PDF page.

    kicad-cli decides the order: copper covers all other layers.
    """
    if not Path(file_path).is_file():
        raise FileNotFoundError(f"File not found: {file_path}")
    names = (cli.resolve_layers(file_path, layers) if layers
             else [n for n in BOARD_IMAGE_LAYERS if n in cli.board_layers(file_path)])
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    cli._run_kicad_cli(
        ["pcb", "export", "pdf", "--layers", ",".join(names), "--output", str(output_path)],
        file_path, "Board PDF export", output_path=output_path)
    return {"output_path": str(output_path), "layers": names}


# ── Schematics ──────────────────────────────────────────────────────────────


def schematic_images(
    file_path: str, output_dir: str, fmt: str = "png", dpi: float = 200,
    pages: list[int] | None = None, region: list[float] | None = None,
    max_previews: int = 4,
) -> tuple[dict, list[bytes]]:
    """Plot every sheet of a schematic (or some pages) as SVG or PNG files.

    Returns (info, previews), with at most max_previews preview PNGs.
    """
    if fmt not in ("svg", "png"):
        raise ValueError(f"Unknown image format {fmt!r}; use 'png' or 'svg'.")
    _check_dpi(dpi)
    box = _check_region(region) if region else None
    with tempfile.TemporaryDirectory() as tmp:
        log = cli._run_kicad_cli(["sch", "export", "svg", "--output", tmp],
                                 file_path, "Schematic image export")
        # kicad-cli lists the files as it plots them, in page order. (Its --pages
        # does not select pages in 8.0.9: it always plots the root, so filter here.)
        plots = sorted(Path(tmp).glob("*.svg"), key=lambda p: log.find(f"/{p.name}'"))
        if not plots:
            raise RuntimeError(f"kicad-cli plotted no sheets of {file_path}.")
        wanted = list(dict.fromkeys(pages)) if pages else list(range(1, len(plots) + 1))
        for page in wanted:
            if not 1 <= page <= len(plots):
                raise ValueError(f"Page {page} does not exist; the schematic has {len(plots)}.")
        sheets, previews = [], []
        for page in wanted:
            svg = plots[page - 1].read_text(encoding="utf-8")
            if box:
                svg = _crop_svg(svg, box)
            target = Path(output_dir) / f"{plots[page - 1].stem}.{fmt}"
            info, png = _finish(svg, target, dpi, "#FFFFFF", len(previews) < max_previews)
            sheets.append({"page": page, **info})
            if png:
                previews.append(png)
    return {"sheets": sheets, "page_count": len(plots), "previews": len(previews)}, previews


def schematic_pdf(file_path: str, output_path: str) -> dict:
    """Export all sheets of a schematic as one PDF, a page per sheet."""
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    cli._run_kicad_cli(["sch", "export", "pdf", "--output", str(output_path)],
                       file_path, "Schematic PDF export", output_path=output_path)
    return {"output_path": str(output_path)}
