"""Tests for autorouting and for running Freerouting."""

import hashlib
import http.client
import io
import os
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest

from kicad_mcp import cli, freerouting, pcb, project, routing
from kicad_mcp.sexp_parser import parse, parse_file, write_file
from tests.conftest import KICAD_MAJOR, needs_footprint_libs, needs_kicad_cli, needs_pcbnew

SRC = Path(cli.__file__).parents[1]
R0805 = "Resistor_SMD:R_0805_2012Metric"


# Tests never download it
needs_freerouting = pytest.mark.skipif(
    not freerouting._program_path().is_file(), reason="Freerouting not downloaded yet")


@pytest.fixture
def board(tmp_path):
    """Four resistors: net A joins R1-R2, B joins R2-R3, GND joins R1, R3 and R4."""
    path = str(tmp_path / "b.kicad_pcb")
    pcb.set_board_outline(path, [(0, 0), (40, 0), (40, 30), (0, 30)])
    for ref, x, y in (("R1", 8, 8), ("R2", 20, 20), ("R3", 32, 8), ("R4", 20, 8)):
        pcb.place_footprint(path, R0805, ref, "1k", x, y)
    for ref, pad, net in (("R1", "1", "A"), ("R2", "1", "A"), ("R2", "2", "B"), ("R3", "2", "B"),
                          ("R1", "2", "GND"), ("R3", "1", "GND"), ("R4", "1", "GND")):
        pcb.assign_net_to_pad(path, ref, pad, net)
    return path


def _without_tracks(path):
    root = parse_file(path)
    tracks = {id(t) for t in routing._tracks(root)}
    root.children = [c for c in root.children if id(c) not in tracks]
    return root


_FONT = "(effects (font (size 3 2) (thickness 0.4)))"
_LINE = '(stroke (width 0.4) (type solid)) (layer "F.Cu")'


@needs_footprint_libs
@needs_pcbnew
class TestCopperDrawings:
    """KiCad's DSN export leaves them out, so tracks used to run through them."""

    def _keepouts(self, board, drawing, footprint=None):
        root = parse_file(board)
        (pcb._find_footprint(root, footprint) if footprint else root).append(parse(drawing))
        write_file(board, root)
        dsn = Path(board).with_suffix(".dsn")
        routing._export_dsn(Path(board), dsn)
        return dsn.read_text().count("keepout")

    @pytest.mark.parametrize("drawing", [
        f"(gr_line (start 14 4) (end 14 12) {_LINE})",
        f"(gr_arc (start 14 4) (mid 16 8) (end 14 12) {_LINE})",
        f"(gr_poly (pts (xy 13 4) (xy 15 4) (xy 15 12)) (fill solid) {_LINE})",
        f'(gr_text "MM" (at 14 8 90) (layer "F.Cu") {_FONT})',
        f'(gr_text_box "MM" (start 12 4) (end 16 12) (border yes) {_FONT} {_LINE})',
    ], ids=["line", "arc", "polygon", "text", "text box"])
    def test_are_fenced(self, board, drawing):
        assert self._keepouts(board, drawing) == 1

    def test_in_footprints_are_fenced(self, board):
        assert self._keepouts(board, f'(fp_text user "MM" (at 6 0) (layer "F.Cu") {_FONT})', "R1") == 1

    @pytest.mark.parametrize("drawing", [
        f"(gr_line (start 8 8) (end 14 12) {_LINE})",
        '(gr_line (start 14 4) (end 14 12) (stroke (width 0.4) (type solid)) (layer "F.SilkS"))',
    ], ids=["on a pad", "not copper"])
    def test_others_are_left_alone(self, board, drawing):
        pcb.move_footprint(board, "R1", 8.9, 8)
        assert self._keepouts(board, drawing) == 0


@needs_footprint_libs
@needs_kicad_cli
@needs_pcbnew
@needs_freerouting
class TestFreerouting:
    def test_routes_and_reports(self, board):
        pcb.add_zone(board, "GND", "B.Cu", [(1, 1), (39, 1), (39, 29), (1, 29)])
        rest = _without_tracks(board)
        result = routing.autoroute(board, timeout=60)
        assert result["status"] == "success" and result["unrouted_nets"] == []
        assert result["before"] == {"tracks": 0, "vias": 0, "length_mm": 0, "unrouted": 4}
        data = pcb.read_pcb(board)
        assert result["after"]["tracks"] == len(data.traces) > 0
        assert result["after"]["vias"] == len(data.vias)
        assert result["after"]["length_mm"] > 50 and result["after"]["unrouted"] == 0
        assert "pcb_fill_zones" in result["note"]
        assert _without_tracks(board) == rest  # nothing but tracks changed
        cli.fill_zones(board)
        assert {v.type for v in cli.run_drc(board)} & {
            "unconnected_items", "shorting_items", "clearance", "tracks_crossing"} == set()

        # Freerouting would rearrange a finished board
        finished = Path(board).read_bytes()
        again = routing.autoroute(board, timeout=60)
        assert again["status"] == "success" and "nothing left to route" in again["note"]
        assert Path(board).read_bytes() == finished

    def test_ignored_class_is_not_a_failure(self, board):
        project.set_net_class(board, "Ground", ["GND"])
        pcb.add_trace(board, "GND", "F.Cu", 0.5, [(19.0875, 8), (19.0875, 5)])
        pcb.add_via(board, "GND", 19.0875, 5)
        result = routing.autoroute(board, timeout=60, ignore_net_classes=["Ground", "Nope"])
        assert result["status"] == "success"
        assert [(n["net"], n["missing"]) for n in result["ignored_nets_unrouted"]] == [("GND", 2)]
        assert result["after"]["unrouted"] == 2
        assert "No net is in net class Nope" in result["note"]
        data = pcb.read_pcb(board)
        gnd = next(n.number for n in data.nets if n.name == "GND")
        assert [t.net for t in data.traces].count(gnd) == 1 and len(data.vias) >= 1
        assert not {v.type for v in cli.run_drc(board)} & {"shorting_items", "clearance"}

    def test_unroutable_net_is_reported_and_kept_tracks_stay(self, board):
        """The closed rule area around R2 keeps the router out, so A and B can't be finished."""
        root = parse_file(board)
        root.children.append(parse(
            '(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "0a0a0a0a-0000-4000-8000-000000000001")'
            ' (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25)'
            ' (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed)'
            ' (footprints allowed)) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))'
            ' (polygon (pts (xy 14 14) (xy 26 14) (xy 26 26) (xy 14 26) (xy 14 14)'
            ' (xy 16 16) (xy 16 24) (xy 24 24) (xy 24 16) (xy 16 16))))'))
        write_file(board, root)
        pcb.add_trace(board, "GND", "F.Cu", 0.5, [(19.0875, 8), (19.0875, 5)])
        kept = routing._tracks(parse_file(board))
        result = routing.autoroute(board, timeout=60, max_passes=3, keep_existing_tracks=True)
        assert result["status"] == "incomplete"
        # Impossible nets make Freerouting give up on others too, not the same ones each time
        assert {n["net"] for n in result["unrouted_nets"]} >= {"A", "B"}
        assert result["after"]["unrouted"] == sum(n["missing"] for n in result["unrouted_nets"])
        assert result["passes"] <= 3
        tracks = routing._tracks(parse_file(board))
        assert all(t in tracks for t in kept)
        assert len({routing._shape(t) for t in tracks}) == len(tracks)

    @pytest.mark.parametrize("drawing", [
        '(gr_text "MMMM" (at 14 8 90) (layer "F.Cu") (effects (font (size 3 2) (thickness 0.4))))',
        '(gr_circle (center 20 8) (end 20 13) (stroke (width 0.4) (type solid)) (fill none)'
        ' (layer "F.Cu"))',
        '(gr_rect (start 1 1) (end 39 29) (stroke (width 0.4) (type solid)) (fill none)'
        ' (layer "F.Cu"))',
    ], ids=["text", "ring around a part", "frame around all parts"])
    def test_copper_drawings_are_obstacles(self, board, drawing):
        root = parse_file(board)
        root.append(parse(drawing))
        write_file(board, root)
        before = _without_tracks(board)
        result = routing.autoroute(board, timeout=60)
        assert result["status"] == "success"
        assert _without_tracks(board) == before
        assert not {"clearance", "shorting_items"} & {v.type for v in cli.run_full_drc(board)}

    def test_parts_outside_the_outline_are_named(self, board):
        """Synced parts start beside the board; more passes don't help there."""
        pcb.move_footprint(board, "R3", 60, 8)
        result = routing.autoroute(board, timeout=60)
        assert result["status"] == "incomplete"
        assert "outside the board outline, where nothing is routed: R3. Move" in result["note"]
        assert "max_passes" not in result["note"]

    @pytest.mark.skipif(KICAD_MAJOR >= 10, reason="KiCad 10 exports it all the same")
    def test_board_that_cannot_be_exported(self, board):
        """KiCad reports this only through a return value, which used to be ignored."""
        root = parse_file(board)
        reference = pcb._find_footprint(root, "R4").find_all("property")[0]
        reference.children[2] = type(reference.children[2])("R1")
        write_file(board, root)
        before = Path(board).read_bytes()
        with pytest.raises(RuntimeError, match="reference that no other.*was not modified"):
            routing.autoroute(board)
        assert Path(board).read_bytes() == before


@pytest.fixture
def fake_java(tmp_path, monkeypatch):
    """Put a shell script in place of java; `-version` answers with version."""
    if sys.platform == "win32":
        pytest.skip("needs a Unix shell")

    def install(script="exit 0", version="21.0.9"):
        exe = tmp_path / "bin" / "java"
        exe.parent.mkdir(exist_ok=True)
        exe.write_text(f'#!/bin/sh\n[ "$1" = -version ] && {{ echo \'openjdk version "{version}"\' >&2;'
                       f' exit 0; }}\n{script}\n')
        exe.chmod(0o755)
        monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    return install


@pytest.fixture
def dsn(tmp_path):
    (tmp_path / "a.dsn").write_text("(pcb a)")
    return str(tmp_path / "a.dsn")


def _jar(path, java=21):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(freerouting._MAIN_CLASS, b"\xca\xfe\xba\xbe\0\0" + (java + 44).to_bytes(2, "big"))
    return str(path)


class TestRun:
    def test_process_that_does_not_stop_is_killed(self, tmp_path, dsn, fake_java, monkeypatch):
        """This used to surface as a raw TimeoutExpired."""
        monkeypatch.setattr(freerouting, "_GRACE", 0.5)
        fake_java(f"echo $$ > {tmp_path}/pid; exec sleep 60")
        with pytest.raises(RuntimeError, match="did not finish within 1 s.*killed"):
            freerouting.run_freerouting(dsn, str(tmp_path / "a.ses"), _jar(tmp_path / "f.jar"), 1)
        pid = int((tmp_path / "pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    def test_pass_and_time_limits_reach_freerouting(self, tmp_path, dsn, fake_java):
        """2.1.0 ignores max_passes without a window, so runs went on for up to 999 passes."""
        ses = tmp_path / "a.ses"
        fake_java(f'echo "$@" > {tmp_path}/args; echo "(session)" > {ses};'
                  ' echo "INFO Auto-router pass #2 on board x was completed in 1 s"')
        run = freerouting.route(dsn, str(ses), _jar(tmp_path / "f.jar"), 3725, 7)
        assert run.passes == 2 and not run.timed_out
        args = (tmp_path / "args").read_text().split()
        assert "--router.stop_pass_no=7" in args and "--router.job_timeout=01:02:05" in args
        assert "-da" in args  # no usage statistics

    def test_newer_release_is_run_without_the_internal_setting(self, tmp_path, dsn, fake_java):
        ses = tmp_path / "a.ses"
        fake_java(f'echo "$@" > {tmp_path}/args; echo "(session)" > {ses}', version="25.0.1")
        freerouting.route(dsn, str(ses), _jar(tmp_path / "f.jar", java=25), 10, 7)
        args = (tmp_path / "args").read_text()
        assert "-mp 7 " in args and "stop_pass_no" not in args

    def test_failures_carry_freeroutings_message(self, tmp_path, dsn, fake_java):
        ses, jar = str(tmp_path / "a.ses"), _jar(tmp_path / "f.jar")
        fake_java('echo "12:00 ERROR bad design"')
        with pytest.raises(RuntimeError, match="wrote no result: .*bad design"):
            freerouting.run_freerouting(dsn, ses, jar)
        fake_java("echo boom >&2; exit 3")
        with pytest.raises(RuntimeError, match="code 3: boom"):
            freerouting.run_freerouting(dsn, ses, jar)

    def test_java_version_is_checked_first(self, tmp_path, dsn, fake_java):
        fake_java(version="17.0.1")
        with pytest.raises(RuntimeError, match="needs Java 21, but Java 17 is installed"):
            freerouting.run_freerouting(dsn, str(tmp_path / "s"), _jar(tmp_path / "f.jar"))
        fake_java(version="1.8.0_392")
        assert freerouting._find_java()[1] == 8

    def test_truncated_jar(self, tmp_path, dsn, fake_java):
        fake_java()
        (tmp_path / "f.jar").write_bytes(b"PK\x03\x04 cut off")
        with pytest.raises(RuntimeError, match="not a complete Freerouting jar"):
            freerouting.run_freerouting(dsn, str(tmp_path / "s"), str(tmp_path / "f.jar"))

    @pytest.mark.skipif(sys.platform == "win32", reason="needs a Unix shell")
    def test_standalone_program_needs_no_java(self, tmp_path, dsn, monkeypatch):
        """And it must not read or write the user's own Freerouting settings."""
        ses, program = tmp_path / "a.ses", tmp_path / "freerouting-cli"
        program.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/args; echo "(session)" > {ses};'
                           ' echo "INFO Auto-routing pass #3 on board x was completed in 1 s"')
        program.chmod(0o755)
        monkeypatch.delenv("FREEROUTING_JAR", raising=False)
        monkeypatch.setattr(freerouting, "_find_java", lambda: pytest.fail("asked for Java"))
        monkeypatch.setattr(freerouting, "get_program", lambda: program)
        assert freerouting.route(dsn, str(ses), max_passes=7).passes == 3
        args = (tmp_path / "args").read_text()
        assert "-mp 7 " in args and "-da" in args and "stop_pass_no" not in args
        assert "--user_data_path=" in args

    def test_missing_input_is_an_error_at_once(self, tmp_path, fake_java):
        fake_java("exec sleep 60")
        with pytest.raises(FileNotFoundError, match="DSN file not found"):
            freerouting.route(str(tmp_path / "none.dsn"), str(tmp_path / "a.ses"), _jar(tmp_path / "f.jar"))


def _archive(asset, content):
    buffer = io.BytesIO()
    if asset.endswith(".zip"):
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr("freerouting-cli.exe", content)
    else:
        with tarfile.open(fileobj=buffer, mode="w:gz") as t:
            info = tarfile.TarInfo("freerouting-cli")
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


class TestDownload:
    @pytest.fixture(params=[("linux", "x86_64"), ("darwin", "arm64"), ("win32", "AMD64"),
                            ("win32", "ARM64")], ids="-".join)
    def archive(self, tmp_path, monkeypatch, request):
        """The archive for one system, which its checksum fits."""
        system, machine = request.param
        monkeypatch.setattr(freerouting, "_cache_dir", lambda: tmp_path)
        monkeypatch.setattr(freerouting.platform, "machine", lambda: machine)
        key = (system, "arm64" if system == "darwin" else "x64")
        asset = freerouting._PROGRAMS[key][0]
        content = _archive(asset, b"the program")
        monkeypatch.setitem(freerouting._PROGRAMS, key, (asset, hashlib.sha256(content).hexdigest()))
        monkeypatch.setattr(freerouting.sys, "platform", system)
        return content

    def _serve(self, monkeypatch, content):
        requests = []

        def urlopen(request, timeout):
            requests.append(request.full_url)
            if isinstance(content, Exception):
                raise content
            return io.BytesIO(content)

        monkeypatch.setattr(freerouting.urllib.request, "urlopen", urlopen)
        return requests

    def test_verified_download_is_cached(self, archive, monkeypatch):
        requests = self._serve(monkeypatch, archive)
        program = freerouting.get_program()
        assert program.read_bytes() == b"the program" and os.access(program, os.X_OK)
        assert freerouting.get_program() == program and len(requests) == 1

    @pytest.mark.parametrize("answer", [b"altered", urllib.error.URLError("no route"),
                                        http.client.IncompleteRead(b"")])
    def test_failed_download_leaves_nothing(self, archive, monkeypatch, answer, tmp_path):
        """A partial download used to be cached for good."""
        self._serve(monkeypatch, answer)
        with pytest.raises(RuntimeError, match="FREEROUTING_JAR"):
            freerouting.get_program()
        assert list(tmp_path.iterdir()) == []

    def test_unknown_system(self, archive, monkeypatch):
        monkeypatch.setattr(freerouting.platform, "machine", lambda: "riscv64")
        with pytest.raises(RuntimeError, match="no standalone Freerouting for .* riscv64.*FREEROUTING_JAR"):
            freerouting.get_program()

    def test_missing_override(self, monkeypatch, dsn, tmp_path):
        monkeypatch.setenv("FREEROUTING_JAR", "/nowhere/f.jar")
        with pytest.raises(RuntimeError, match="/nowhere/f.jar, which does not exist"):
            freerouting.route(dsn, str(tmp_path / "a.ses"))


def test_ignored_net_classes_are_taken_out_of_the_dsn():
    """Freerouting 2.1 has an option for this but ignores it without a window."""
    dsn = ('(network\n    (net A\n      (pins R1-1 R2-1)\n    )\n    (net "GND A(1)"\n'
           '      (pins R1-2 "R3-(x)"\n            R4-1)\n    )\n'
           '    (class kicad_default A\n      (circuit\n      )\n    )\n'
           '    (class Ground\n            "GND A(1)"\n      (circuit\n      )\n    )\n  )')
    out = freerouting.without_net_classes(dsn, ["Ground"])
    assert "R3-(x)" not in out and "(pins R1-1 R2-1)" in out
    assert out.count("(") == dsn.count("(") - 2  # the pins list and the one in "R3-(x)"
    assert "(pins R1-1" not in freerouting.without_net_classes(dsn, ["Default"])


def test_arc_length():
    quarter = parse("(arc (start 1 0) (mid 0.70710678 0.70710678) (end 0 1))")
    assert routing._length(quarter) == pytest.approx(3.14159265 / 2, abs=1e-6)
    assert routing._length(parse("(segment (start 0 0) (end 3 4))")) == 5


def test_deleted_tracks_leave_their_groups():
    root = parse('(kicad_pcb (net 0 "") (segment (start 0 0) (end 1 0) (uuid "t"))'
                 ' (group "g" (uuid "g") (members "t" "f")) (group "h" (uuid "h") (members "t")))')
    routing._take_over_tracks(root, parse('(kicad_pcb (net 0 ""))'), stays=lambda item: False)
    assert routing._tracks(root) == []
    assert [g.find("members").children[1:] for g in root.find_all("group")] == [["f"]]


SESSION = """(session "my (board"
  (base_design b)
  (routes
    (resolution um 10)
    (parser
      (string_quote ")
      (host_cad "KiCad's Pcbnew")
    )
    (library_out
    )
    (network_out
      (net "A(1)"
        (wire (path F.Cu 2500 100000 -100000 200000 -100000))
      )
    )
  )
)
"""


class TestSessionCheck:
    """KiCad 8.0.9 uses up all memory on a session cut off after its name.

    So these never give a damaged file to pcbnew.
    """

    @pytest.fixture
    def refused(self, tmp_path, monkeypatch):
        def no_pcbnew(*args, **kwargs):
            raise AssertionError("the damaged file reached pcbnew")

        monkeypatch.setattr(cli, "_run_pcbnew", no_pcbnew)
        board = tmp_path / "b.kicad_pcb"
        write_file(str(board), pcb._make_empty_pcb())

        def check(text, message):
            (tmp_path / "a.ses").write_text(text)
            with pytest.raises(RuntimeError, match=message):
                cli.import_ses(str(board), str(tmp_path / "a.ses"))
        return check

    @pytest.mark.parametrize("text, message", [
        ("", "not one"), ("junk", "not one"), ("(pcb x (routes (library_out)))", "not one"),
        ("(session cut off", "cut off"), ("(session x)", "no routes"),
        ("(session x (base_design x))", "no routes"),
        (SESSION + ")", "too many"), (SESSION + "(session", "follows"), (SESSION + "x", "not one"),
        (SESSION.replace('board"', "board"), "no end"),
    ])
    def test_damaged(self, refused, text, message):
        refused(text, message)

    def test_cut_anywhere(self, refused):
        complete = SESSION.rstrip()
        for length in range(len(complete)):
            refused(complete[:length], "not a complete Specctra session file")

    def test_missing_file(self, tmp_path):
        with pytest.raises(RuntimeError, match="Can't read the routed session"):
            cli._check_session(str(tmp_path / "none.ses"))

    @needs_pcbnew
    def test_complete_one_is_imported(self, tmp_path):
        board = str(tmp_path / "b.kicad_pcb")
        pcb.set_board_outline(board, [(0, 0), (40, 0), (40, 30), (0, 30)])
        pcb.add_trace(board, "A(1)", "F.Cu", 0.5, [(1, 1), (2, 2)])
        (tmp_path / "a.ses").write_text(SESSION)
        cli.import_ses(board, str(tmp_path / "a.ses"))
        track, = pcb.read_pcb(board).traces
        assert (track.start.x, track.start.y, track.end.x, track.end.y) == (10, 10, 20, 10)


@needs_pcbnew
@pytest.mark.skipif(sys.platform != "linux", reason="needs RLIMIT_DATA")
def test_child_that_needs_too_much_memory_is_stopped():
    with pytest.raises(RuntimeError, match="more than 0.25 GB of memory"):
        cli._run_pcbnew("x = bytearray(300 << 20)", memory=256 << 20)


@needs_pcbnew
class TestPcbnewSaves:
    @pytest.fixture
    def zone_board(self, tmp_path):
        path = str(tmp_path / "b.kicad_pcb")
        pcb.set_board_outline(path, [(0, 0), (40, 0), (40, 30), (0, 30)])
        pcb.add_zone(path, "GND", "B.Cu", [(1, 1), (39, 1), (39, 29), (1, 29)])
        return path

    @pytest.mark.parametrize("edit", [cli.fill_zones, lambda p: cli.set_copper_layers(p, 4)])
    def test_reader_never_sees_a_partial_board(self, zone_board, edit):
        """pcbnew truncates and rewrites the file it saves to."""
        inode = os.stat(zone_board).st_ino
        os.link(zone_board, zone_board + ".hardlink")
        before = Path(zone_board).read_bytes()
        edit(zone_board)
        assert os.stat(zone_board).st_ino != inode
        assert Path(zone_board + ".hardlink").read_bytes() == before != Path(zone_board).read_bytes()

    def test_project_file_is_left_alone(self, zone_board):
        pro = Path(zone_board).with_suffix(".kicad_pro")
        pro.write_text('{"text_variables": {"Größe": "5 µm"}, "x_other_tool": {"a": 0.30000000000000004}}',
                       encoding="utf-8")
        before = pro.read_bytes()
        cli.set_copper_layers(zone_board, 4)
        cli.fill_zones(zone_board)
        assert pro.read_bytes() == before
        assert {p.name for p in pro.parent.iterdir()} == {"b.kicad_pcb", "b.kicad_pro"}

    def test_failed_save_changes_nothing(self, zone_board):
        before = Path(zone_board).read_bytes()
        with pytest.raises(RuntimeError, match="unknown or disabled layer"):
            cli.set_copper_layers(zone_board, 4, ["In9.Cu"])
        assert Path(zone_board).read_bytes() == before

    def test_net_classes_of_an_old_board_move_to_the_project(self, zone_board):
        """KiCad 5 kept them in the board, where KiCad 8 doesn't write them any more."""
        text = Path(zone_board).read_text()
        old = ('(net_class "Old" "" (clearance 0.33) (trace_width 0.44) (via_dia 0.8) (via_drill 0.4)'
               ' (uvia_dia 0.3) (uvia_drill 0.1) (add_net "GND"))')
        Path(zone_board).write_text(text.rstrip().removesuffix(")") + old + "\n)\n")
        cli.fill_zones(zone_board)
        classes = {c["name"]: c for c in project.list_net_classes(zone_board)["classes"]}
        assert classes["Old"]["track_width"] == 0.44

    @pytest.mark.skipif(sys.platform != "linux", reason="needs PR_SET_PDEATHSIG")
    def test_child_dies_with_its_server(self, tmp_path):
        script = ("import sys\nfrom kicad_mcp import cli\n"
                  "cli._run_pcbnew('import os, time; open(sys.argv[1], \"w\").write(str(os.getpid()));"
                  " time.sleep(60)'.replace('sys.argv[1]', repr(sys.argv[1])))\n")
        pid_file = tmp_path / "pid"
        parent = subprocess.Popen([sys.executable, "-c", script, str(pid_file)],
                                  stdin=subprocess.DEVNULL,
                                  env={**os.environ, "PYTHONPATH": str(SRC)})
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        child = int(pid_file.read_text())
        parent.send_signal(signal.SIGKILL)
        parent.wait(10)
        while time.monotonic() < deadline:
            stat = Path(f"/proc/{child}/stat")
            if not stat.exists() or stat.read_text().split()[2] == "Z":
                return
            time.sleep(0.05)
        os.kill(child, signal.SIGKILL)
        pytest.fail("the pcbnew child outlived its server")
