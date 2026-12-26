"""Images, PDFs, 3D models, Gerbers and fab packages, checked by opening the results."""

import asyncio
import csv
import json
import os
import re
import shutil
import sys
import zipfile
import zlib

import pytest

from kicad_mcp import cli, pcb, render, schematic, server
from tests.conftest import (
    needs_footprint_libs, needs_kicad_cli, needs_svg_converter, needs_symbol_libs,
)
from tests.test_bom_netlist import _set_flag
from tests.test_checks import _add_sheet

R0603 = "Resistor_SMD:R_0603_1608Metric"
HEADER = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
LAYERS_4 = """
	(layers
		(0 "F.Cu" signal "top (sig)")
		(1 "In1.Cu" power)
		(2 "In2.Cu" signal)
		(31 "B.Cu" signal)
"""


@pytest.fixture
def board4(tmp_path):
    """4-layer 40x30 mm board at (100, 50): R1 on top, R2 at the bottom, J1 through-hole."""
    path = tmp_path / "b.kicad_pcb"
    pcb.set_board_outline(str(path), [(100, 50), (140, 50), (140, 80), (100, 80)])
    pcb.place_footprint(str(path), R0603, "R1", "10k", 110, 60)
    pcb.place_footprint(str(path), R0603, "R2", "10k", 130, 70, rotation=90)
    pcb.flip_footprint(str(path), "R2")
    pcb.place_footprint(str(path), HEADER, "J1", "conn", 120, 60)
    text = path.read_text()
    text, n = re.subn(r"\s*\(layers\s*\(0 \"F.Cu\"[^)]*\)\s*\(31 \"B.Cu\"[^)]*\)\n",
                      lambda m: LAYERS_4, text, count=1)
    assert n == 1
    path.write_text(text)
    for layer, y in (("F.Cu", 55), ("In1.Cu", 65), ("In2.Cu", 75)):
        pcb.add_trace(str(path), "SIG", layer, 0.5, [(105, y), (135, y)])
    return path


def _png_pixels(path):
    """Decode an 8-bit RGB PNG into rows of (r, g, b)."""
    data, pos, idat = open(path, "rb").read(), 8, b""
    while pos < len(data):
        size, kind = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + size]
        if kind == b"IHDR":
            width, height = int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big")
            assert body[8] == 8 and body[12] == 0
            channels = {2: 3, 6: 4}[body[9]]
        elif kind == b"IDAT":
            idat += body
        pos += size + 12
    raw, stride, rows = zlib.decompress(idat), width * channels, []
    prior = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        mode, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b, c = prior[i], prior[i - channels] if i >= channels else 0
            p = a + b - c
            paeth = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
            line[i] = (line[i] + (0, a, b, (a + b) // 2, paeth)[mode]) & 255
        rows.append([tuple(line[i:i + 3]) for i in range(0, stride, channels)])
        prior = line
    return rows


# ── Images ──────────────────────────────────────────────────────────────────


@needs_kicad_cli
@needs_footprint_libs
@needs_svg_converter
def test_board_png_is_cropped_and_to_scale(board4, tmp_path):
    # Notes far off the board must not shrink it
    text = board4.read_text().rstrip()
    board4.write_text(text[:-1] + '(gr_text "far" (at -300 -200) (layer "Dwgs.User")'
                      ' (effects (font (size 1 1)))))\n')
    png = tmp_path / "out" / "b.png"
    info, preview = render.board_image(str(board4), str(png), dpi=127, margin=2)  # 5 px/mm
    assert info["region_mm"] == [98, 48, 142, 82]
    assert info["dpi"] == 127
    assert abs(info["width_px"] - 220) <= 1 and abs(info["height_px"] - 170) <= 1

    rows = _png_pixels(png)
    def at(x, y):
        return rows[round((y - 48) * 5)][round((x - 98) * 5)]
    background = (0, 0x10, 0x23)
    assert at(99, 49) == background == at(125, 65)  # In1.Cu is not in the default layers
    red = at(125, 55)
    assert red[0] > 150 and red[1] < 100 and red[2] < 100  # the F.Cu trace
    assert at(120, 50) != background  # board edge

    assert preview.startswith(b"\x89PNG")
    small = tmp_path / "preview.png"
    small.write_bytes(preview)
    assert abs(max(render._png_size(small)) - render.PREVIEW_PX) <= 1


@needs_kicad_cli
@needs_footprint_libs
@needs_svg_converter
def test_silkscreen_is_drawn_over_copper(board4, tmp_path):
    """kicad-cli always plots copper last, which hides silkscreen under pours."""
    text = board4.read_text().rstrip()
    board4.write_text(text[:-1] + '(gr_line (start 125 53) (end 125 57)'
                      ' (stroke (width 0.5) (type solid)) (layer "F.SilkS")))\n')
    png = tmp_path / "b.png"
    def crossing(layers):
        render.board_image(str(board4), str(png), layers, dpi=254, preview=False,
                           region=[120, 53, 130, 57])
        return _png_pixels(png)[20][50]
    silk, copper = crossing(["F.Cu", "F.SilkS"]), crossing(["F.SilkS", "F.Cu"])
    assert silk[1] > 150 > 100 > copper[1]
    render.board_image(str(board4), str(png), dpi=254, preview=False, region=[120, 53, 130, 57])
    assert _png_pixels(png)[20][50] == silk


@needs_kicad_cli
@needs_footprint_libs
@needs_svg_converter
def test_mirror_and_region(board4, tmp_path):
    png = tmp_path / "b.png"
    pcb.add_trace(str(board4), "SIG", "B.Cu", 0.5, [(105, 58), (110, 58)])
    render.board_image(str(board4), str(png), ["B.Cu"], dpi=127, region=[140, 80, 100, 50],
                       mirror=True, background="white", preview=False)
    row = _png_pixels(png)[40]
    assert len(row) in (200, 201)
    assert row[200 - 37] != (255, 255, 255) and row[37] == (255, 255, 255)


@needs_kicad_cli
@needs_footprint_libs
@needs_svg_converter
def test_png_size_is_capped(board4, tmp_path, monkeypatch):
    monkeypatch.setattr(render.svg_to_png, "__defaults__", ("#FFFFFF", 300))
    info, _ = render.board_image(str(board4), str(tmp_path / "b.png"), dpi=2400, preview=False)
    assert abs(info["width_px"] - 300) <= 1 and info["dpi"] < 200
    monkeypatch.undo()
    monkeypatch.setattr(render, "MAX_FILE_AREA_PX", 40_000)
    info, _ = render.board_image(str(board4), str(tmp_path / "b.png"), dpi=2400, preview=False)
    assert 38_000 < info["width_px"] * info["height_px"] < 41_000
    with pytest.raises(ValueError, match="dpi"):
        render.board_image(str(board4), str(tmp_path / "b.png"), dpi=0)


@needs_kicad_cli
@needs_footprint_libs
def test_svg_works_without_converter_but_png_explains(board4, tmp_path, monkeypatch):
    monkeypatch.setattr(render, "find_converter", lambda: None)
    info, preview = render.board_image(str(board4), str(tmp_path / "b.svg"))
    assert preview is None and "install" in info["preview"]
    assert "<svg" in (tmp_path / "b.svg").read_text()
    with pytest.raises(RuntimeError, match="rsvg-convert.*ImageMagick.*Inkscape"):
        render.board_image(str(board4), str(tmp_path / "b.png"))


@pytest.mark.parametrize("name", ["rsvg-convert", "magick", "inkscape", "convert"])
def test_each_converter(tmp_path, monkeypatch, name):
    path = shutil.which(name)
    if not path or (name == "convert" and sys.platform == "win32"):  # a disk tool there
        pytest.skip(f"{name} not installed")
    monkeypatch.setattr(render, "find_converter",
                        lambda: ("magick" if name == "convert" else name, path))
    svg, png = tmp_path / "a.svg", tmp_path / "a.png"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm" '
                   'viewBox="0 0 20 10"><rect x="10" width="10" height="10" fill="#FF0000"/></svg>')
    info = render.svg_to_png(str(svg), str(png), 254, "#001023")
    assert (info["width_px"], info["height_px"]) == (200, 100)
    row = _png_pixels(png)[50]
    assert row[50] == (0, 0x10, 0x23) and row[150] == (255, 0, 0)


def test_layer_names_are_checked(board4_text_only):
    path = board4_text_only
    assert cli.resolve_layers(path, ["F.Silkscreen", "F.SilkS", "top (sig)", "In1.Cu"]) == [
        "F.SilkS", "F.Cu", "In1.Cu"]
    with pytest.raises(ValueError, match="In3.Cu.*Available: F.Cu, In1.Cu"):
        cli.resolve_layers(path, ["In3.Cu"])


@pytest.fixture
def board4_text_only(tmp_path):
    path = tmp_path / "t.kicad_pcb"
    path.write_text(f'(kicad_pcb (version 20240108){LAYERS_4}\t\t(37 "F.SilkS" user "F.Silkscreen")'
                    '\n\t)\n\t(gr_text "(layers" (at 0 0)))\n')
    return str(path)


def test_board_box_covers_all_shapes(tmp_path):
    def box(*shapes):
        path = tmp_path / "s.kicad_pcb"
        path.write_text("(kicad_pcb " + " ".join(shapes) + ")")
        return render.board_box(str(path))
    edge = '(layer "Edge.Cuts")'
    assert box() is None
    assert box(f"(gr_circle (center 10 10) (end 13 14) {edge})") == pytest.approx((5, 5, 15, 15))
    # Half circle through (15, 10): bulges beyond its three points only if they are off-axis
    assert box(f"(gr_arc (start 6 7) (mid 15 10) (end 6 13) {edge})") == pytest.approx(
        (6, 5, 15, 15))
    assert box(f"(gr_arc (start 6 13) (mid 15 10) (end 6 7) {edge})") == pytest.approx(
        (6, 5, 15, 15))
    assert box(f'(footprint "x" (at 100 50 90) (fp_line (start 0 0) (end 10 2) {edge}))',
               '(gr_line (start 0 0) (end 500 500) (layer "F.SilkS"))') == pytest.approx(
        (100, 40, 102, 50))


@needs_kicad_cli
@needs_symbol_libs
@needs_svg_converter
def test_schematic_images_and_pdf(tmp_path):
    root, child = tmp_path / "top.kicad_sch", tmp_path / "child.kicad_sch"
    schematic.place_symbol(str(root), "Device:R", "R1", "10k", "", 63.5, 63.5)
    schematic.place_symbol(str(child), "Device:C", "C1", "100n", "", 127, 50.8)
    _add_sheet(root)

    info, previews = render.schematic_images(str(root), str(tmp_path / "img"), max_previews=1)
    assert info["page_count"] == 2 and len(previews) == 1
    assert [os.path.basename(s["output_path"]) for s in info["sheets"]] == [
        "top.png", "top-child.png"]
    assert all(abs(s["width_px"] - 2339) <= 1 for s in info["sheets"])  # A4 at 200 dpi

    only, _ = render.schematic_images(str(root), str(tmp_path / "two"), "svg", pages=[2],
                                      region=[120, 40, 140, 60])
    assert [s["page"] for s in only["sheets"]] == [2]
    svg = (tmp_path / "two" / "top-child.svg").read_text()
    assert ">C1<" in svg and 'viewBox="120.0000 40.0000 20.0000 20.0000"' in svg
    with pytest.raises(ValueError, match="has 2"):
        render.schematic_images(str(root), str(tmp_path / "x"), pages=[3])

    pdf = tmp_path / "pdf" / "s.pdf"
    server.schematic_export_pdf(str(root), str(pdf))
    data = pdf.read_bytes()
    assert data.startswith(b"%PDF") and len(re.findall(rb"/Type\s*/Page\b", data)) == 2


@needs_kicad_cli
@needs_footprint_libs
@needs_svg_converter
def test_image_tool_returns_image_through_mcp(board4, tmp_path):
    async def call(**args):
        result = await server.mcp.call_tool("pcb_export_image", {
            "file_path": str(board4), "output_path": str(tmp_path / "b.png"), **args})
        return result[0] if isinstance(result, tuple) else result
    text, image = asyncio.run(call())
    assert json.loads(text.text)["output_path"] == str(tmp_path / "b.png")
    assert image.type == "image" and image.mimeType == "image/png"
    assert len(asyncio.run(call(return_image=False))) == 1


@needs_kicad_cli
@needs_footprint_libs
def test_board_pdf_and_3d(board4, tmp_path):
    server.pcb_export_pdf(str(board4), str(tmp_path / "pdf" / "b.pdf"))
    assert (tmp_path / "pdf" / "b.pdf").read_bytes().startswith(b"%PDF")
    for fmt, name, magic in (("step", "b.step", b"ISO-10303"), ("vrml", "b.wrl", b"#VRML"),
                             ("glb", "b.glb", b"glTF")):
        out = tmp_path / "3d" / name
        server.pcb_export_3d(str(board4), str(out), fmt)
        assert out.read_bytes().startswith(magic)


@needs_kicad_cli
@needs_footprint_libs
def test_exports_check_input_and_output_files(board4, tmp_path):
    before = board4.read_bytes()
    fixture = os.path.join(os.path.dirname(__file__), "fixtures", "simple.kicad_sch")
    sch = shutil.copy(fixture, str(tmp_path / "s.kicad_sch"))
    for call in (lambda: server.pcb_export_pdf(str(board4), str(board4)),
                 lambda: server.schematic_export_pdf(sch, str(board4)),
                 lambda: server.schematic_export_bom(sch, str(board4))):
        with pytest.raises(ValueError, match="Refusing"):
            call()
    assert board4.read_bytes() == before
    for call in (lambda: server.pcb_run_drc(sch), lambda: server.pcb_export_gerbers(sch, "x"),
                 lambda: server.pcb_export_image(sch, "x.png"),
                 lambda: server.schematic_run_erc(str(board4)),
                 lambda: server.schematic_export_bom(str(board4), "x.csv")):
        with pytest.raises(ValueError, match="Not a (board|schematic) file"):
            call()


def test_3d_format_is_validated(tmp_path):
    with pytest.raises(ValueError, match="step, vrml, glb"):
        cli.export_3d("b.kicad_pcb", "b.stl", "stl")
    with pytest.raises(ValueError, match="format is 'step'"):
        cli.export_3d("b.kicad_pcb", "b.glb")


# ── Fab files ───────────────────────────────────────────────────────────────


def _file_functions(paths):
    functions = {}
    for path in paths:
        m = re.search(r"TF\.FileFunction,([^*\n]+)", open(path).read())
        if m:
            functions[m[1]] = path
    return functions


@needs_kicad_cli
@needs_footprint_libs
def test_gerbers_are_the_fabrication_layers(board4, tmp_path):
    files = cli.export_gerbers(str(board4), str(tmp_path / "g"))
    functions = _file_functions(files)
    drill = [f for f in functions if "Plat" in f]
    assert len(drill) == 1
    assert set(functions) - set(drill) == {
        "Copper,L1,Top", "Copper,L2,Inr", "Copper,L3,Inr", "Copper,L4,Bot",
        "Soldermask,Top", "Soldermask,Bot", "Paste,Top", "Paste,Bot",
        "Legend,Top", "Legend,Bot", "Profile,NP"}
    # The In1.Cu trace runs at y = 65 (Gerber: Y up, 6 decimals)
    assert "Y-65000000D01*" in open(functions["Copper,L2,Inr"]).read()

    more = cli.export_gerbers(str(board4), str(tmp_path / "g2"), ["F.Fab", "Dwgs.User"])
    assert len(more) == len(files) + 2


def _cpl(path):
    with open(path, newline="") as f:
        return {r["Designator"]: r for r in csv.DictReader(f)}


@needs_kicad_cli
@needs_footprint_libs
@needs_symbol_libs
def test_manufacturing_from_schematic(board4, tmp_path):
    pcb.place_footprint(str(board4), R0603, "R3", "10k", 110, 70)
    pcb.place_footprint(str(board4), R0603, "R4", "10k", 115, 70)
    sch = tmp_path / "b.kicad_sch"
    for i, (ref, symbol, footprint) in enumerate((
            ("R1", "Device:R", R0603), ("R2", "Device:R", R0603), ("R3", "Device:R", R0603),
            ("J1", "Connector_Generic:Conn_01x02", HEADER))):
        schematic.place_symbol(str(sch), symbol, ref, "10k" if ref != "J1" else "conn",
                               footprint, 50.8 + 25.4 * i, 63.5)
        schematic.set_symbol_property(str(sch), ref, "LCSC", "C2" if ref == "J1" else "C25804")
    _set_flag(sch, "R3", "dnp", "yes")

    result = cli.export_manufacturing(str(board4), str(tmp_path / "m"), refill_zones=False)
    cpl, bom = _cpl(tmp_path / "m" / "cpl-jlcpcb.csv"), _cpl(tmp_path / "m" / "bom-jlcpcb.csv")
    assert set(cpl) == {"R1", "R2", "R4"}
    assert list(bom) == ["R1,R2"] and bom["R1,R2"]["LCSC Part Number"] == "C25804"
    assert result["bom_dropped"] == ["J1"] and result["not_fitted"] == ["R3"]
    assert result["placed_without_bom"] == ["R4"]
    assert result["bom_missing_lcsc"] == [] and result["warnings"] == []
    names = zipfile.ZipFile(result["zip_path"]).namelist()
    assert "bom-jlcpcb.csv" in names and not any("Fab" in n or "Courtyard" in n for n in names)

    # CPL coordinates are the middle of the pads, in the Gerber frame (Y up)
    for fp in pcb.read_pcb(str(board4)).footprints:
        if fp.reference in cpl:
            row = cpl[fp.reference]
            xs, ys = zip(*((p.absolute_position.x, p.absolute_position.y) for p in fp.pads))
            assert float(row["Mid X"][:-2]) == pytest.approx(sum(xs) / 2)
            assert float(row["Mid Y"][:-2]) == pytest.approx(-sum(ys) / 2)
            assert row["Layer"] == ("Top" if fp.layer == "F.Cu" else "Bottom")

    result = cli.export_manufacturing(str(board4), str(tmp_path / "t"), refill_zones=False,
                                      include_through_hole=True)
    assert "J1" in _cpl(tmp_path / "t" / "cpl-jlcpcb.csv")
    assert _cpl(tmp_path / "t" / "bom-jlcpcb.csv")["J1"]["LCSC Part Number"] == "C2"
    assert result["bom_dropped"] == []


@needs_kicad_cli
@needs_footprint_libs
def test_manufacturing_bom_sources(board4, tmp_path):
    result = cli.export_manufacturing(str(board4), str(tmp_path / "m"), refill_zones=False)
    assert "no schematic" in result["warnings"][0]
    with pytest.raises(FileNotFoundError):
        cli.export_manufacturing(str(board4), str(tmp_path / "n"), bom_path="missing.csv")
    assert not (tmp_path / "n").exists()

    bom_csv = tmp_path / "bom.csv"
    bom_csv.write_text('Reference,Value,LCSC\n"R1, R2",10k,C25804\n', encoding="utf-8-sig")
    result = cli.export_manufacturing(str(board4), str(tmp_path / "c"), bom_path=str(bom_csv),
                                      refill_zones=False)
    assert list(_cpl(tmp_path / "c" / "bom-jlcpcb.csv")) == ["R1,R2"]
    assert result["bom_missing_lcsc"] == [] and result["placed_without_bom"] == []
