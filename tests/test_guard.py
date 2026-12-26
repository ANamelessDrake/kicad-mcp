"""Tests for file type checks, locking and open-in-KiCad warnings."""

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from kicad_mcp import (
    board_edit, board_queries, board_read, board_repair, cli, guard, pcb, project, routing, schematic,
)
from kicad_mcp.sexp_parser import parse_file
from tests.conftest import needs_footprint_libs, needs_pcbnew, needs_symbol_libs

FIXTURES = Path(__file__).parent / "fixtures"
SRC = Path(guard.__file__).parents[1]
SQUARE = [(0, 0), (10, 0), (10, 10)]
PRO = {
    "board": {"design_settings": {"rules": {}}},
    "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}], "netclass_patterns": []},
}


@pytest.fixture
def board(tmp_path):
    return shutil.copy(FIXTURES / "simple.kicad_pcb", tmp_path / "b.kicad_pcb")


@pytest.fixture
def sch(tmp_path):
    return shutil.copy(FIXTURES / "simple.kicad_sch", tmp_path / "s.kicad_sch")


def _uuid(path, tag):
    return str(parse_file(str(path)).find(tag).find("uuid").children[1])


SCHEMATIC_EDITS = {
    "add_wire": lambda p: schematic.add_wire(p, [(0, 0), (2.54, 0)]),
    "add_label": lambda p: schematic.add_label(p, "A", 0, 0),
    "add_labels_batch": lambda p: schematic.add_labels_batch(p, [{"name": "A", "x": 0, "y": 0}]),
    "add_global_label": lambda p: schematic.add_global_label(p, "A", 0, 0),
    "add_power_symbol": lambda p: schematic.add_power_symbol(p, "GND", 0, 0),
    "add_power_symbols_batch": lambda p: schematic.add_power_symbols_batch(
        p, [{"name": "GND", "x": 0, "y": 0}]),
    "add_no_connect": lambda p: schematic.add_no_connect(p, 0, 0),
    "add_no_connects_batch": lambda p: schematic.add_no_connects_batch(p, [{"x": 0, "y": 0}]),
    "move_symbol": lambda p: schematic.move_symbol(p, "R1", 0, 0),
    "set_symbol_property": lambda p: schematic.set_symbol_property(p, "R1", "Value", "x"),
    "set_lib_symbol_property": lambda p: schematic.set_lib_symbol_property(p, "A:B", "Value", "x"),
    "rename_label": lambda p: schematic.rename_label(p, "A", "B"),
    "delete_lib_symbol": lambda p: schematic.delete_lib_symbol(p, "A:B"),
    "cleanup_lib_symbols": schematic.cleanup_lib_symbols,
    "modify_lib_symbol_pin": lambda p: schematic.modify_lib_symbol_pin(p, "A:B", "1", "input"),
    "annotate": schematic.annotate,
    "delete_many": lambda p: schematic.delete_many(p, ["x"]),
    "delete_by_uuid": lambda p: schematic.delete_by_uuid(p, "x"),
    "read_schematic": schematic.read_schematic,
    "get_pin_positions": lambda p: schematic.get_pin_positions(p, "R1"),
}
SCHEMATIC_STARTERS = {
    "place_symbol": lambda p: schematic.place_symbol(p, "Device:R", "R9", "1k", "", 0, 0),
    "add_lib_symbol": lambda p: schematic.add_lib_symbol(p, "T:X", [{"number": "1"}]),
}
BOARD_EDITS = {
    "add_trace": lambda p: pcb.add_trace(p, "GND", "F.Cu", 0.2, SQUARE),
    "add_via": lambda p: pcb.add_via(p, "GND", 1, 1),
    "add_zone": lambda p: pcb.add_zone(p, "GND", "F.Cu", SQUARE),
    "add_mounting_hole": lambda p: pcb.add_mounting_hole(p, 1, 1),
    "move_footprint": lambda p: pcb.move_footprint(p, "R1", 1, 1),
    "flip_footprint": lambda p: pcb.flip_footprint(p, "R1"),
    "assign_net_to_pad": lambda p: pcb.assign_net_to_pad(p, "R1", "1", "GND"),
    "set_zone_net": lambda p: pcb.set_zone_net(p, "x", "GND"),
    "delete_by_uuid": lambda p: pcb.delete_by_uuid(p, "x"),
    "delete_footprint": lambda p: pcb.delete_footprint(p, "R1"),
    "delete_footprints_batch": lambda p: pcb.delete_footprints_batch(p, ["R1"]),
    "delete_elements_batch": lambda p: pcb.delete_elements_batch(p, ["x"]),
    "autoroute": lambda p: pcb.autoroute(p, strategy="simple"),
    "add_traces": lambda p: board_edit.add_traces(
        p, [{"net_name": "GND", "layer": "F.Cu", "width": 0.2, "points": SQUARE}]),
    "add_vias": lambda p: board_edit.add_vias(p, [{"net_name": "GND", "x": 1, "y": 1}]),
    "move_footprints": lambda p: board_edit.move_footprints(p, [{"reference": "R1", "x": 1}]),
    "set_footprint_flags": lambda p: board_edit.set_footprint_flags(p, ["R1"], dnp=True),
    "add_keepout": lambda p: board_edit.add_keepout(p, "F.Cu", SQUARE),
    "update_zone": lambda p: board_edit.update_zone(p, "x", name="n"),
    "add_text": lambda p: board_edit.add_text(p, "t", 1, 1),
    "add_graphic": lambda p: board_edit.add_graphic(p, "polygon", "F.SilkS", points=SQUARE),
    "add_board_cutouts": lambda p: board_edit.add_board_cutouts(p, [{"circle": [1, 1, 1]}]),
    "add_stitching_vias": lambda p: board_edit.add_stitching_vias(p, "x"),
    "footprint_details": lambda p: board_queries.footprint_details(p, "R1"),
    "net_details": lambda p: board_queries.net_details(p, "GND"),
    "statistics": board_queries.statistics,
    "check_placement": board_queries.check_placement,
    "repair_uuids": board_repair.repair_uuids,
    "read_board": board_read.read_board,
    "list_footprints": board_read.list_footprints,
    "list_nets": board_read.list_nets,
    "fill_zones": cli.fill_zones,
    "set_copper_layers": lambda p: cli.set_copper_layers(p, 4),
    "read_pcb": pcb.read_pcb,
}
BOARD_STARTERS = {
    "place_footprint": lambda p: pcb.place_footprint(
        p, "Resistor_SMD:R_0603_1608Metric", "R9", "1k", 1, 1),
    "place_footprint_array": lambda p: pcb.place_footprint_array(
        p, "Resistor_SMD:R_0603_1608Metric", "R", "1k", 2, start_index=8),
    "set_board_outline": lambda p: pcb.set_board_outline(p, SQUARE),
}


def _params(calls):
    return pytest.mark.parametrize("call", calls.values(), ids=calls.keys())


class TestFileType:
    @_params(SCHEMATIC_EDITS | SCHEMATIC_STARTERS)
    def test_schematic_functions_refuse_a_board(self, board, call):
        before = Path(board).read_bytes()
        with pytest.raises(ValueError, match="Not a schematic file"):
            call(str(board))
        assert Path(board).read_bytes() == before

    @_params(BOARD_EDITS | BOARD_STARTERS)
    def test_board_functions_refuse_a_schematic(self, sch, call):
        before = Path(sch).read_bytes()
        with pytest.raises(ValueError, match="Not a board file"):
            call(str(sch))
        assert Path(sch).read_bytes() == before

    def test_content_must_match_extension(self, board, tmp_path):
        disguised = shutil.copy(board, tmp_path / "really_a_board.kicad_sch")
        before = Path(disguised).read_bytes()
        with pytest.raises(ValueError, match="doesn't match its content"):
            schematic.add_label(str(disguised), "A", 0, 0)
        assert Path(disguised).read_bytes() == before

    def test_write_refuses_mismatched_content(self, sch, board):
        from kicad_mcp.sexp_parser import write_file

        before = Path(sch).read_bytes()
        with pytest.raises(ValueError, match="doesn't match its content"):
            write_file(str(sch), parse_file(str(board)))
        assert Path(sch).read_bytes() == before


class TestMissingFile:
    @_params(SCHEMATIC_EDITS)
    def test_schematic_edits_do_not_create(self, tmp_path, call):
        with pytest.raises(FileNotFoundError, match="Schematic file not found"):
            call(str(tmp_path / "typo.kicad_sch"))
        assert os.listdir(tmp_path) == []

    @_params(BOARD_EDITS)
    def test_board_edits_do_not_create(self, tmp_path, call):
        with pytest.raises(FileNotFoundError, match="Board file not found"):
            call(str(tmp_path / "typo.kicad_pcb"))
        assert os.listdir(tmp_path) == []

    @needs_symbol_libs
    @_params(SCHEMATIC_STARTERS)
    def test_schematic_starters_create(self, tmp_path, call):
        path = tmp_path / "new.kicad_sch"
        call(str(path))
        assert parse_file(str(path)).tag == "kicad_sch"

    @needs_footprint_libs
    @_params(BOARD_STARTERS)
    def test_board_starters_create(self, tmp_path, call):
        path = tmp_path / "new.kicad_pcb"
        call(str(path))
        assert parse_file(str(path)).tag == "kicad_pcb"

    def test_missing_directory_is_named(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="Directory does not exist.*nowhere"):
            pcb.set_board_outline(str(tmp_path / "nowhere" / "b.kicad_pcb"), SQUARE)

    def test_sync_needs_the_schematic(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="Schematic file not found"):
            pcb.sync_from_schematic(str(tmp_path / "s.kicad_sch"), str(tmp_path / "b.kicad_pcb"))
        assert os.listdir(tmp_path) == []

    def test_custom_rules_need_a_project(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            project.set_custom_rules(str(tmp_path / "typo.kicad_pro"), "(rule x)")
        assert os.listdir(tmp_path) == []


def _run_workers(script, *arg_lists):
    """Run a script in one process per argument list, and wait for all of them."""
    env = {**os.environ, "PYTHONPATH": str(SRC), "KICAD_MCP_LOCK_TIMEOUT": "60"}
    workers = [
        subprocess.Popen([sys.executable, "-c", script, *map(str, args)], env=env,
                         stderr=subprocess.PIPE, text=True)
        for args in arg_lists
    ]
    errors = [w.communicate(timeout=100)[1] for w in workers]
    assert [w.returncode for w in workers] == [0] * len(workers), errors


def _locked_elsewhere(path):
    """Whether another thread would find path locked right now."""
    result = []

    def try_lock():
        try:
            with guard.file_lock(path, timeout=0):
                result.append(False)
        except guard.FileBusyError:
            result.append(True)

    thread = threading.Thread(target=try_lock)
    thread.start()
    thread.join()
    return result[0]


class TestLocking:
    def test_no_edit_is_lost_between_processes(self, board, tmp_path):
        link = tmp_path / "link.kicad_pcb"  # one file, two names
        link.symlink_to(board)
        script = (
            "import sys\nfrom kicad_mcp import pcb\n"
            "for i in range(10): pcb.add_via(sys.argv[1], 'N' + sys.argv[2], int(sys.argv[2]), i)\n"
        )
        _run_workers(script, *[(board if n % 2 else link, n) for n in range(4)])
        data = pcb.read_pcb(str(board))
        assert len(data.vias) == 1 + 40
        assert {n.name for n in data.nets} >= {f"N{n}" for n in range(4)}
        assert len({n.number for n in data.nets}) == len(data.nets)
        assert link.is_symlink()

    def test_no_edit_is_lost_between_threads(self, sch):
        def add(n):
            for i in range(10):
                schematic.add_label(str(sch), f"T{n}_{i}", n, i)

        threads = [threading.Thread(target=add, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        names = {lbl.name for lbl in schematic.read_schematic(str(sch)).labels}
        assert names >= {f"T{n}_{i}" for n in range(4) for i in range(10)}

    def test_no_project_edit_is_lost(self, tmp_path):
        pro = tmp_path / "p.kicad_pro"
        pro.write_text(json.dumps(PRO))
        script = (
            "import sys\nfrom kicad_mcp import project\n"
            "for i in range(10): project.set_net_class(sys.argv[1], f'C{sys.argv[2]}_{i}')\n"
        )
        # The board and schematic paths address the same project file
        _run_workers(script, *[(pro.with_suffix(s), n) for n, s in
                               enumerate((".kicad_pro", ".kicad_pcb", ".kicad_sch"))])
        assert len(project.list_net_classes(str(pro))["classes"]) == 1 + 30

    @needs_pcbnew
    def test_no_edit_is_lost_while_pcbnew_saves(self, board, tmp_path):
        done = tmp_path / "done"
        script = (
            "import sys, time\nfrom pathlib import Path\nfrom kicad_mcp import cli, pcb\n"
            "board, job, done = sys.argv[1], sys.argv[2], Path(sys.argv[3])\n"
            "if job == 'fill':\n"
            "    for _ in range(3):\n"
            "        cli.fill_zones(board)\n"
            "        time.sleep(0.2)\n"
            "    done.touch()\n"
            "else:\n"
            "    added = 0\n"
            "    while not done.exists():\n"
            "        pcb.add_via(board, 'GND', 20, added % 50)\n"
            "        added += 1\n"
            "        time.sleep(0.02)\n"
            "    done.with_name('added').write_text(str(added))\n"
        )
        _run_workers(script, (board, "fill", done), (board, "via", done))
        added = int((tmp_path / "added").read_text())
        assert added > 3
        assert len(pcb.read_pcb(str(board)).vias) == 1 + added

    @pytest.mark.skipif(sys.platform == "win32", reason="lock files are never removed there")
    def test_replaced_lock_file_is_noticed(self, board, monkeypatch):
        """A waiter may open a lock file just before its holder removes it.

        Locking that orphan would exclude nobody, since newcomers create a new file.
        """
        real = guard._try_os_lock
        opened = []

        def lock_after_holder_left(fd):
            if not opened:
                next(guard.lock_dir().iterdir()).unlink()
            opened.append(fd)
            return real(fd)

        monkeypatch.setattr(guard, "_try_os_lock", lock_after_holder_left)
        with guard.file_lock(board):
            assert len(opened) == 2
            assert len(os.listdir(guard.lock_dir())) == 1

    def test_opposite_orders_do_not_deadlock(self, tmp_path):
        script = (
            "import sys\nfrom kicad_mcp import guard\n"
            "for _ in range(200):\n"
            "    with guard.file_lock(sys.argv[1], sys.argv[2], timeout=30): pass\n"
        )
        a, b = tmp_path / "a", tmp_path / "b"
        _run_workers(script, (a, b), (b, a), (a, b), (b, a))

    def test_busy_file_gives_a_clear_error(self, board, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_LOCK_TIMEOUT", "0.2")
        before = Path(board).read_bytes()
        started, release = threading.Event(), threading.Event()

        def hold():
            with guard.file_lock(board, operation="autoroute"):
                started.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        started.wait(10)
        try:
            with pytest.raises(guard.FileBusyError, match=rf"autoroute \(process {os.getpid()}"):
                pcb.add_via(str(board), "GND", 1, 1)
        finally:
            release.set()
            holder.join()
        assert Path(board).read_bytes() == before
        assert pcb.add_via(str(board), "GND", 1, 1)

    def test_lock_is_released_when_its_process_dies(self, board):
        script = (
            "import sys, time\nfrom kicad_mcp import guard\n"
            "with guard.file_lock(sys.argv[1]):\n    print('held', flush=True)\n    time.sleep(60)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", script, str(board)],
                                  env={**os.environ, "PYTHONPATH": str(SRC)},
                                  stdout=subprocess.PIPE, text=True)
        assert holder.stdout.readline() == "held\n"
        with pytest.raises(guard.FileBusyError), guard.file_lock(board, timeout=0.1):
            pass
        holder.kill()
        holder.wait(10)
        holder.stdout.close()
        with guard.file_lock(board, timeout=5):
            pass

    def test_reentrant_and_leaves_no_files(self, board):
        with guard.file_lock(board), guard.file_lock(board):
            pcb.add_via(str(board), "GND", 1, 1)
            if sys.platform != "win32":  # an open file can't be removed there, so they stay
                assert len(os.listdir(guard.lock_dir())) == 1
        assert sys.platform == "win32" or os.listdir(guard.lock_dir()) == []
        assert os.listdir(Path(board).parent) == ["b.kicad_pcb"]

    def test_autoroute_holds_the_lock_throughout(self, board, monkeypatch):
        """pcbnew can rewrite the project file as well, so both are held."""
        held = {}
        project_file = Path(board).with_suffix(".kicad_pro")

        def route(*_args):
            held.update({p: _locked_elsewhere(p) for p in (board, project_file)})
            return {}

        monkeypatch.setattr(routing, "_autoroute_freerouting", route)
        pcb.autoroute(str(board))
        assert held == {board: True, project_file: True}

    def test_sync_holds_both_files(self, sch, board, monkeypatch):
        held = {}

        def export(*_args, **_kwargs):
            held.update({p: _locked_elsewhere(p) for p in (sch, board)})
            raise RuntimeError("no netlist")

        monkeypatch.setattr(cli, "export_netlist", export)
        pcb.sync_from_schematic(str(sch), str(board))
        assert held == {sch: True, board: True}


class TestAtomicWrite:
    def test_umask_is_not_touched(self, tmp_path, monkeypatch):
        def fail(_mask):
            raise AssertionError("os.umask changes the whole process, not one thread")

        monkeypatch.setattr(os, "umask", fail)
        pcb.set_board_outline(str(tmp_path / "n.kicad_pcb"), SQUARE)
        assert os.stat(tmp_path / "n.kicad_pcb").st_mode & 0o777 == 0o666 & ~guard._UMASK


def _kicad_opens(path):
    """Create the lock file KiCad 8.0.9 makes for an open file (observed from its editors)."""
    lock = Path(path).with_name(f"~{Path(path).name}.lck")
    lock.write_text('{"hostname":"bench","username":"ada"}')
    return lock


class TestOpenInKiCad:
    def test_board_edit_warns_and_still_happens(self, board):
        _kicad_opens(board)
        with guard.collect_warnings() as warnings:
            pcb.add_via(str(board), "GND", 1, 1)
        assert len(pcb.read_pcb(str(board)).vias) == 2
        assert len(warnings) == 1
        assert "b.kicad_pcb is open in KiCad by ada on bench" in warnings[0]
        assert "Revert" in warnings[0]

    def test_no_warning_when_closed_or_nothing_written(self, board, sch):
        with guard.collect_warnings() as warnings:
            pcb.add_via(str(board), "GND", 1, 1)
            _kicad_opens(board)
            pcb.delete_elements_batch(str(board), ["missing"])
            schematic.add_label(str(sch), "A", 0, 0)
        assert warnings == []

    def test_edit_through_symlink_warns(self, board, tmp_path):
        _kicad_opens(board)
        (tmp_path / "other").mkdir()
        link = tmp_path / "other" / "link.kicad_pcb"
        link.symlink_to(board)
        with guard.collect_warnings() as warnings:
            pcb.add_via(str(link), "GND", 1, 1)
        assert len(warnings) == 1

    def test_sub_sheet_warns_when_root_is_open(self, sch, tmp_path):
        """KiCad only locks the root schematic, not the sheets it loads with it."""
        root = tmp_path / "root.kicad_sch"
        root.write_text(
            '(kicad_sch (version 20231120) (sheet (property "Sheetname" "S")'
            ' (property "Sheetfile" "s.kicad_sch")))'
        )
        unrelated = tmp_path / "unrelated.kicad_sch"
        unrelated.write_text("(kicad_sch (version 20231120))")
        _kicad_opens(unrelated)
        with guard.collect_warnings() as warnings:
            schematic.add_label(str(sch), "A", 0, 0)
            assert warnings == []
            _kicad_opens(root)
            schematic.add_label(str(sch), "B", 0, 0)
        assert len(warnings) == 1 and "root.kicad_sch is open" in warnings[0]

    @pytest.mark.parametrize("opened", ["p.kicad_pcb", "p.kicad_sch"])
    def test_project_edit_warns_when_an_editor_is_open(self, tmp_path, opened):
        pro = tmp_path / "p.kicad_pro"
        pro.write_text(json.dumps(PRO))
        _kicad_opens(tmp_path / opened)
        with guard.collect_warnings() as warnings:
            project.set_net_class(str(pro), "Power")
            project.set_custom_rules(str(pro), "(rule x)")
        assert len(warnings) == 2
        assert all("Close and reopen" in w for w in warnings)

    @needs_pcbnew
    def test_pcbnew_edit_warns(self, board):
        _kicad_opens(board)
        with guard.collect_warnings() as warnings:
            cli.fill_zones(str(board))
        assert len(warnings) == 1
