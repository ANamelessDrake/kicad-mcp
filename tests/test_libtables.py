"""Tests for library table resolution, checked against KiCad where possible."""

import os
import json

import pytest

from kicad_mcp import library, libinfo, libtables, pcb, schematic
from tests.conftest import KICAD_MAJOR, needs_kicad_cli
from tests.library_helpers import (
    ROOT_UUID, library_symbol_issues, row, simple_symbol, symbol_lib, table,
)

FOOTPRINT = ('(footprint "{0}" (version 20240108) (generator "test") (layer "F.Cu") '
             '(descr "custom {0}") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")))')

# The installed version's variable, e.g. KICAD8_SYMBOL_DIR
SYMBOL_VAR = libtables._variable("SYMBOL_DIR")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """An isolated KiCad setup: project, global tables and an installed directory.

    Library "Lib" exists as good/ (1 pin) and other/ (2 pins).
    """
    class Env:
        root = tmp_path
        project = tmp_path / "project"
        config = tmp_path / "config" / libtables.kicad_version()
        good = tmp_path / "good" / "lib.kicad_sym"
        other = tmp_path / "other" / "lib.kicad_sym"

        def project_table(self, *rows, kind="symbol"):
            (self.project / libtables._TABLE_FILES[kind]).write_text(table(kind, *rows))

        def global_table(self, *rows, kind="symbol"):
            (self.config / libtables._TABLE_FILES[kind]).write_text(table(kind, *rows))

        def variables(self, **variables):
            (self.config / "kicad_common.json").write_text(
                json.dumps({"environment": {"vars": variables or None}}))

        def pins(self, lib_id="Lib:Part"):
            symbol = library.load_symbol(*lib_id.split(":"), self.project)
            return None if symbol is None else len(symbol.find("symbol").find_all("pin"))

    e = Env()
    installed = tmp_path / "installed"
    for directory in (e.project, e.config, e.good.parent, e.other.parent, installed):
        directory.mkdir(parents=True)
    e.good.write_text(symbol_lib(simple_symbol(pins=1)))
    e.other.write_text(symbol_lib(simple_symbol(pins=2)))
    (installed / "Stock.kicad_sym").write_text(symbol_lib(simple_symbol(pins=3)))
    (e.project / "t.kicad_pro").write_text("{}")
    for name in ("KICAD_SYMBOL_DIR", "KICAD8_SYMBOL_DIR", "KICAD9_SYMBOL_DIR",
                 "KICAD10_SYMBOL_DIR", "KICAD6_SYMBOL_DIR", "MYLIBS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(SYMBOL_VAR, str(installed))
    monkeypatch.setenv(SYMBOL_VAR.replace("SYMBOL", "FOOTPRINT"), str(tmp_path / "no-footprints"))
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    e.installed = installed
    return e


def _apply(env, monkeypatch, case):
    """Set up a table arrangement; returns the pin count expected, or None."""
    good, other = str(env.good), str(env.other)
    if case == "project":
        (env.project / "l.kicad_sym").write_text(env.good.read_text())
        env.project_table(row("Lib", "${KIPRJMOD}/l.kicad_sym"))
        return 1
    if case == "global":
        env.global_table(row("Lib", good))
        return 1
    if case == "project beats global":
        env.project_table(row("Lib", good))
        env.global_table(row("Lib", other))
        return 1
    if case == "disabled project entry blocks global":
        env.project_table(row("Lib", good, extra="(disabled)"))
        env.global_table(row("Lib", good))
        return None
    if case == "hidden is still usable":
        env.project_table(row("Lib", good, extra="(hidden)"))
        return 1
    if case == "missing file blocks global":
        env.project_table(row("Lib", str(env.root / "nope.kicad_sym")))
        env.global_table(row("Lib", good))
        return None
    if case == "type is case insensitive":
        env.project_table(row("Lib", good, type_="Kicad"))
        return 1
    if case == "unquoted":
        env.project_table(f"(lib (name Lib)(type KiCad)(uri {env.good.as_posix()})(options \"\")(descr \"\"))")
        return 1
    if case == "user variable":
        env.variables(MYLIBS=str(env.good.parent))
        env.project_table(row("Lib", "${MYLIBS}/lib.kicad_sym"))
        return 1
    if case == "nested user variable":
        env.variables(MYLIBS="${BASE}/good", BASE=str(env.root))
        env.project_table(row("Lib", "${MYLIBS}/lib.kicad_sym"))
        return 1
    if case == "parenthesised variable":
        env.variables(MYLIBS=str(env.good.parent))
        env.project_table(row("Lib", "$(MYLIBS)/lib.kicad_sym"))
        return 1
    if case == "environment beats user variable":
        env.variables(MYLIBS=str(env.other.parent))
        monkeypatch.setenv("MYLIBS", str(env.good.parent))
        env.project_table(row("Lib", "${MYLIBS}/lib.kicad_sym"))
        return 1
    if case == "older version's variable":
        monkeypatch.delenv(SYMBOL_VAR)
        env.variables(**{SYMBOL_VAR: str(env.good.parent)})
        env.project_table(row("Lib", "${KICAD6_SYMBOL_DIR}/lib.kicad_sym"))
        return 1
    raise AssertionError(case)


CASES = [
    "project", "global", "project beats global", "disabled project entry blocks global",
    "hidden is still usable", "missing file blocks global", "type is case insensitive",
    "unquoted", "user variable", "nested user variable", "parenthesised variable",
    "environment beats user variable", "older version's variable",
]


@pytest.mark.parametrize("case", CASES)
def test_resolution(env, monkeypatch, case):
    assert _apply(env, monkeypatch, case) == env.pins()


@needs_kicad_cli
@pytest.mark.parametrize("case", CASES)
def test_kicad_resolves_the_same_way(env, monkeypatch, case):
    """KiCad finds the expected library (and no other) in the same setup."""
    if case == "type is case insensitive" and KICAD_MAJOR >= 10:
        pytest.skip("it no longer is")
    expected = _apply(env, monkeypatch, case)
    if expected is None:
        # Embed a good copy from elsewhere: KiCad must fail to find the library
        reference = env.root / "reference"
        reference.mkdir()
        (reference / "sym-lib-table").write_text(table("symbol", row("Lib", str(env.good))))
        assert library_symbol_issues(env.project, ["Lib:Part"], load_from=reference)
    else:
        assert library_symbol_issues(env.project, ["Lib:Part"]) == []


@needs_kicad_cli
def test_kicad_comparison_can_fail(env):
    """Guards the oracle: a symbol from another library is reported."""
    env.project_table(row("Lib", str(env.other)))
    reference = env.root / "reference"
    reference.mkdir()
    (reference / "sym-lib-table").write_text(table("symbol", row("Lib", str(env.good))))
    assert library_symbol_issues(env.project, ["Lib:Part"], load_from=reference)


def test_installed_directory_is_the_last_resort(env):
    assert env.pins("Stock:Part") == 3
    env.global_table(row("Stock", str(env.good)))
    assert env.pins("Stock:Part") == 1
    env.global_table(row("Stock", str(env.good), extra="(disabled)"))
    assert env.pins("Stock:Part") is None


def test_changes_that_leave_the_file_time_alone_are_seen(env):
    """Windows gives two changes in quick succession the same time."""
    files = {env.config / "sym-lib-table": lambda i: env.global_table(row("Lib", "${MYLIBS}/lib.kicad_sym")),
             env.config / "kicad_common.json": lambda i: env.variables(
                 MYLIBS=str((env.good, env.other)[i].parent)),
             env.good: lambda i: env.good.write_text(symbol_lib(simple_symbol(pins=1 + 3 * i)))}

    def write(i):
        for path, change in files.items():
            change(i)
            os.utime(path, (1e9, 1e9))

    write(0)
    assert env.pins() == 1
    write(1)
    assert env.pins() == 2
    env.global_table(row("Lib", str(env.good)))
    os.utime(env.config / "sym-lib-table", (1e9, 1e9))
    assert env.pins() == 4


def test_builtin_variables_without_environment(env, monkeypatch):
    monkeypatch.delenv(SYMBOL_VAR)
    monkeypatch.setenv("KICAD_SYMBOL_DIR", str(env.installed))
    for name in ("KICAD8_SYMBOL_DIR", "KICAD7_SYMBOL_DIR"):
        assert libtables.expand_path(f"${{{name}}}/x") == f"{env.installed}/x"
    third_party = libtables.expand_path("${KICAD8_3RD_PARTY}/x").replace("\\", "/").lower()
    assert third_party.endswith(f"/kicad/{libtables.kicad_version()}/3rdparty/x")
    assert libtables.expand_path("${UNKNOWN_THING}/x") == "${UNKNOWN_THING}/x"


def test_problems_are_reported(env):
    env.project_table(
        row("Db", "${KIPRJMOD}/x.kicad_dbl", type_="Database"),
        row("Off", str(env.good), extra="(disabled)"),
        row("Var", "${NOT_DEFINED}/x.kicad_sym"),
        row("Gone", "/nonexistent/x.kicad_sym"),
        row("Dir", str(env.good.parent)),
        row("Lib", str(env.good)),
        row("Lib", str(env.other)),
    )
    env.global_table(row("Lib", str(env.other)))
    listed = libinfo.list_libraries("symbol", project_dir=env.project)["symbol_libraries"]
    problems = [(lib["name"], lib["source"], lib.get("problem", "")) for lib in listed]
    expected = [
        ("Db", "project", "unsupported library type 'Database'"),
        ("Off", "project", "disabled"),
        ("Var", "project", "undefined path variable ${NOT_DEFINED}"),
        ("Gone", "project", "does not exist"),
        ("Dir", "project", "is not a .kicad_sym file"),
        ("Lib", "project", ""),
        ("Lib", "project", "hidden by the project table's entry"),
        ("Lib", "global", "hidden by the project table's entry"),
        ("Stock", "installed", ""),
    ]
    assert len(problems) == len(expected)
    for (name, source, problem), (want_name, want_source, want) in zip(problems, expected):
        assert (name, source) == (want_name, want_source)
        assert want in problem and bool(want) == bool(problem)

    # Searching skips them, and says so for the project's own libraries
    found = library.search_library("symbol", "part", project_dir=env.project)
    assert found["results"] == ["Lib:Part", "Stock:Part"]
    assert any(p.startswith("Db: unsupported") for p in found["problems"])


def test_unreadable_table_is_reported(env):
    (env.project / "sym-lib-table").write_text('(sym_lib_table (lib (name "x"')
    result = libinfo.list_libraries("symbol", project_dir=env.project)
    assert "Cannot read library table" in result["table_problems"][0]
    assert [lib["name"] for lib in result["symbol_libraries"]] == ["Stock"]
    with pytest.raises(ValueError, match="Cannot read library table"):
        library.load_symbol("Stock", "Part", env.project)


def test_list_libraries_filters(env):
    env.project_table(row("Lib", str(env.good)))
    result = libinfo.list_libraries("symbol", "project", "ABOUT li", env.project)
    assert [lib["name"] for lib in result["symbol_libraries"]] == ["Lib"]
    assert "footprint_libraries" not in result
    assert libinfo.list_libraries("symbol", query="zzz")["symbol_libraries"] == []
    for bad in ({"kind": "sym"}, {"source": "user"}):
        with pytest.raises(ValueError, match="Unknown"):
            libinfo.list_libraries(**bad)


def test_project_is_found_from_a_sheet_in_a_subfolder(env):
    env.project_table(row("Lib", str(env.good)))
    sheets = env.project / "sheets" / "power"
    sheets.mkdir(parents=True)
    assert libtables.find_project_dir(sheets / "psu.kicad_sch") == env.project
    assert library.load_symbol("Lib", "Part", sheets) is not None
    # Without any project nearby, the folder itself is used
    assert libtables.find_project_dir(env.good) == env.good.parent


def test_config_dir_falls_back_to_the_newest_version(tmp_path, monkeypatch):
    monkeypatch.setattr(libtables, "kicad_version", lambda: "8.0")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path))
    for version in ("7.0", "9.0", "10.0", "backup"):
        (tmp_path / version).mkdir()
    assert libtables.config_dir() == tmp_path / "10.0"
    (tmp_path / "8.0").mkdir()
    assert libtables.config_dir() == tmp_path / "8.0"


def test_place_symbol_uses_the_project_library(env):
    env.project_table(row("Lib", str(env.good)), row("Off", str(env.good), extra="(disabled)"))
    sch = str(env.project / "t.kicad_sch")
    schematic.place_symbol(sch, "Lib:Part", "U1", "x", "", 50.8, 50.8)
    assert [c.lib_id for c in schematic.read_schematic(sch).symbols] == ["Lib:Part"]
    with pytest.raises(ValueError, match="'Off' is unusable: disabled"):
        schematic.place_symbol(sch, "Off:Part", "U2", "x", "", 50.8, 50.8)


def test_power_symbols_use_the_project_library(env):
    (env.project / "p.kicad_sym").write_text(symbol_lib(simple_symbol("VMOTOR")))
    env.project_table(row("power", "${KIPRJMOD}/p.kicad_sym"))
    sch = str(env.project / "t.kicad_sch")
    empty = f'(kicad_sch (version 20231120) (generator "x") (uuid "{ROOT_UUID}") (lib_symbols))'
    (env.project / "t.kicad_sch").write_text(empty)
    schematic.add_power_symbol(sch, "VMOTOR", 50.8, 50.8)
    batch = env.project / "u.kicad_sch"
    batch.write_text(empty)
    schematic.add_power_symbols_batch(str(batch), [{"name": "VMOTOR", "x": 0, "y": 0}])
    for path in (env.project / "t.kicad_sch", batch):
        assert "power:VMOTOR" in path.read_text()


def test_place_footprint_uses_the_global_table(env):
    lib = env.root / "Custom.pretty"
    lib.mkdir()
    (lib / "Thing.kicad_mod").write_text(FOOTPRINT.format("Thing"))
    env.global_table(row("Mine", str(lib)), kind="footprint")
    board = str(env.project / "t.kicad_pcb")
    pcb.place_footprint(board, "Mine:Thing", "J1", "x", 10, 10)
    assert '"Mine:Thing"' in (env.project / "t.kicad_pcb").read_text()
    assert library.list_library_footprints("custom thing", project_dir=env.project) == [
        "Mine:Thing"]
    with pytest.raises(ValueError, match="No footprint library named 'Nope'"):
        pcb.place_footprint(board, "Nope:Thing", "J2", "x", 10, 10)
