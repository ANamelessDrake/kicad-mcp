"""Resolve KiCad library nicknames to files, the way KiCad does.

A nickname is looked up in the project's library table, then in the user's
global table, then among the libraries installed with KiCad. The first table
row with the nickname decides, even when that row is disabled or broken: KiCad
does not go on to the next table, so falling through here would silently use a
different library than KiCad does.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .sexp_parser import RawFloat, SexpList, SexpNode, SexpParseError, parse_file

_DEFAULT_SYMBOL_DIRS = ("/usr/share/kicad/symbols", "/usr/local/share/kicad/symbols")
_DEFAULT_FOOTPRINT_DIRS = ("/usr/share/kicad/footprints", "/usr/local/share/kicad/footprints")
_DEFAULT_MODEL_DIRS = ("/usr/share/kicad/3dmodels", "/usr/local/share/kicad/3dmodels")

_DEFAULT_VERSION = "8.0"  # assumed if KiCad can't be asked
_KNOWN_MAJORS = (10, 9, 8)
KINDS = ("symbol", "footprint")
_TABLE_FILES = {"symbol": "sym-lib-table", "footprint": "fp-lib-table"}
_SUFFIXES = {"symbol": ".kicad_sym", "footprint": ".pretty"}

# How far above a file to look for its project (sheets kept in subfolders).
_MAX_PROJECT_LEVELS = 3


@lru_cache(maxsize=1)
def kicad_version() -> str:
    """The installed KiCad's version as its folders are named, e.g. "8.0"."""
    exe = shutil.which("kicad-cli")
    if exe:
        try:
            result = subprocess.run([exe, "version"], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return _DEFAULT_VERSION
        match = re.search(r"^(\d+\.\d+)\.", result.stdout, re.MULTILINE)
        if match:
            return match.group(1)
    return _DEFAULT_VERSION


def _variable(suffix: str) -> str:
    """The installed version's name of a path variable, e.g. KICAD8_SYMBOL_DIR."""
    return f"KICAD{kicad_version().split('.')[0]}_{suffix}"


def _resolve_dir(suffix: str, defaults: tuple[str, ...]) -> Path:
    others = [f"KICAD{major}_{suffix}" for major in _KNOWN_MAJORS]
    for var in (f"KICAD_{suffix}", _variable(suffix), *others):
        value = os.environ.get(var)
        if value:
            return Path(value)
    for d in defaults:
        if Path(d).exists():
            return Path(d)
    return Path(defaults[0])


def symbol_dir() -> Path:
    """Directory holding KiCad's .kicad_sym symbol libraries."""
    return _resolve_dir("SYMBOL_DIR", _DEFAULT_SYMBOL_DIRS)


def footprint_dir() -> Path:
    """Directory holding KiCad's .pretty footprint libraries."""
    return _resolve_dir("FOOTPRINT_DIR", _DEFAULT_FOOTPRINT_DIRS)


def config_dir() -> Path:
    """The user's KiCad settings directory (global tables, kicad_common.json).

    KICAD_CONFIG_HOME replaces the base directory, not the version folder
    below it. Falls back to the newest version present if the installed
    one has none.
    """
    override = os.environ.get("KICAD_CONFIG_HOME")
    if override:
        base = Path(override)
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Preferences" / "kicad"
    elif os.name == "nt" and os.environ.get("APPDATA"):
        base = Path(os.environ["APPDATA"]) / "kicad"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kicad"

    preferred = base / kicad_version()
    if preferred.is_dir() or not base.is_dir():
        return preferred
    versions = [d for d in base.iterdir() if d.is_dir() and re.fullmatch(r"\d+\.\d+", d.name)]
    return max(versions, key=lambda d: tuple(map(int, d.name.split("."))), default=preferred)


def _user_data_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "kicad" / kicad_version()


# ── Path variables ──────────────────────────────────────────────────────────

_ENV_REF_RE = re.compile(r"\$\{([^}]+)\}|\$\(([^)]+)\)|\$([A-Za-z_]\w*)")
_VERSIONED_VAR_RE = re.compile(r"KICAD\d*_(\w+)")


@lru_cache(maxsize=8)
def _common_vars_cached(path: str, _mtime_ns: int) -> dict[str, str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        user_vars = data["environment"]["vars"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(user_vars, dict):  # null when none are configured
        return {}
    return {str(k): str(v) for k, v in user_vars.items()}


def _common_vars() -> dict[str, str]:
    """Path variables the user configured in KiCad (kicad_common.json)."""
    path = config_dir() / "kicad_common.json"
    try:
        return _common_vars_cached(str(path), path.stat().st_mtime_ns)
    except OSError:
        return {}


def _lookup_var(name: str, project_dir: Path | None) -> str | None:
    if name == "KIPRJMOD":
        return str(project_dir) if project_dir is not None else None
    user_vars = _common_vars()
    # KiCad lets the external environment win over its own settings
    value = os.environ.get(name) or user_vars.get(name)
    if value:
        return value
    # KiCad maps the variables of any version (KICAD6_SYMBOL_DIR...) to the
    # current location when that exact name is not defined.
    if name == "KISYS3DMOD":
        name = "KICAD_3DMODEL_DIR"
    if name == "KICAD_USER_TEMPLATE_DIR":
        return str(_user_data_dir() / "template")
    match = _VERSIONED_VAR_RE.fullmatch(name)
    if not match:
        return None
    suffix = match.group(1)
    current = _variable(suffix)
    value = os.environ.get(current) or user_vars.get(current)
    if value:
        return value
    if suffix == "SYMBOL_DIR":
        return str(symbol_dir())
    if suffix == "FOOTPRINT_DIR":
        return str(footprint_dir())
    if suffix == "3DMODEL_DIR":
        return str(_resolve_dir("3DMODEL_DIR", _DEFAULT_MODEL_DIRS))
    if suffix == "TEMPLATE_DIR":
        return str(symbol_dir().parent / "template")
    if suffix == "3RD_PARTY":
        return str(_user_data_dir() / "3rdparty")
    return None


def expand_path(text: str, project_dir: Path | None = None) -> str:
    """Expand ${VAR}, $(VAR) and $VAR in a KiCad path.

    Variables come from the environment, then KiCad's own settings, then
    KiCad's built-in defaults. Unknown references are left as they are.
    """
    def substitute(m: re.Match) -> str:
        value = _lookup_var(m.group(1) or m.group(2) or m.group(3), project_dir)
        return m.group(0) if value is None else value

    for _ in range(5):  # values may themselves contain references
        expanded = _ENV_REF_RE.sub(substitute, text)
        if expanded == text:
            break
        text = expanded
    return text


# ── Tables ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Library:
    """One library entry and where it came from.

    problem says why the library cannot be used (None when it can);
    warning flags something KiCad would treat differently.
    """

    name: str
    kind: str
    path: Path
    source: str  # "project", "global" or "installed"
    type: str = "KiCad"
    description: str = ""
    problem: str | None = None
    warning: str | None = None

    @property
    def usable(self) -> bool:
        return self.problem is None


@dataclass(frozen=True)
class _Row:
    name: str
    type: str
    uri: str
    description: str
    disabled: bool


def _atom_text(node: SexpNode) -> str:
    return node.text if isinstance(node, RawFloat) else str(node)


def _is_set(node: SexpList | None) -> bool:
    return node is not None and (len(node.children) < 2 or str(node.children[1]) != "no")


@lru_cache(maxsize=64)
def _table_rows_cached(path: str, _mtime_ns: int) -> tuple[_Row, ...]:
    rows = []
    for lib in parse_file(path).find_all("lib"):
        values = {
            tag: _atom_text(value) if (value := lib.find_value(tag)) is not None else ""
            for tag in ("name", "type", "uri", "descr")
        }
        if values["name"]:
            rows.append(_Row(values["name"], values["type"], values["uri"], values["descr"],
                             _is_set(lib.find("disabled"))))
    return tuple(rows)


def _table_rows(path: Path) -> tuple[_Row, ...]:
    """Rows of a library table; empty if there is no such file.

    Raises ValueError if the table exists but cannot be read.
    """
    try:
        return _table_rows_cached(str(path), path.stat().st_mtime_ns)
    except FileNotFoundError:
        return ()
    except (OSError, SexpParseError, UnicodeDecodeError) as exc:
        raise ValueError(f"Cannot read library table {path}: {exc}") from exc


def _library_from_row(row: _Row, kind: str, source: str, project_dir: Path | None) -> Library:
    expanded = expand_path(row.uri, project_dir)
    path = Path(expanded)
    problem = warning = None
    if row.disabled:
        problem = "disabled in the library table"
    elif row.type.lower() != "kicad":
        problem = f"unsupported library type {row.type!r} (only 'KiCad' libraries can be read)"
    elif unresolved := _ENV_REF_RE.search(expanded):
        problem = f"undefined path variable {unresolved.group(0)} in {row.uri!r}"
    else:
        if not path.is_absolute() and project_dir is not None:
            path = project_dir / path
            warning = "relative path: KiCad needs ${KIPRJMOD}/... to find this library"
        if not path.exists():
            problem = f"{path} does not exist"
        elif path.is_dir() != (kind == "footprint"):
            expected = "a .pretty directory" if kind == "footprint" else "a .kicad_sym file"
            problem = f"{path} is not {expected}"
    return Library(row.name, kind, path, source, row.type, row.description, problem, warning)


def find_project_dir(path: str | Path) -> Path:
    """Directory of the KiCad project that a file or folder belongs to.

    That is the nearest folder, at most three levels up, with a .kicad_pro
    file or a library table; otherwise the folder itself.
    """
    path = Path(path).expanduser().absolute()
    start = path if path.is_dir() else path.parent
    for folder in (start, *start.parents[:_MAX_PROJECT_LEVELS]):
        if any((folder / name).is_file() for name in _TABLE_FILES.values()):
            return folder
        if next(folder.glob("*.kicad_pro"), None) is not None:
            return folder
    return start


def _table_paths(kind: str, project_dir: Path | None) -> list[tuple[str, Path]]:
    tables = [("global", config_dir() / _TABLE_FILES[kind])]
    if project_dir is not None:
        tables.insert(0, ("project", project_dir / _TABLE_FILES[kind]))
    return tables


def installed_dir(kind: str) -> Path:
    """Directory of the libraries of this kind that came with KiCad."""
    return symbol_dir() if kind == "symbol" else footprint_dir()


def resolve_library(kind: str, name: str, project_dir: Path | None = None) -> Library | None:
    """Find the library a nickname refers to, or None if nothing defines it.

    The result may be unusable; check its problem. Raises ValueError if a
    library table is unreadable.
    """
    if project_dir is not None:
        project_dir = find_project_dir(project_dir)
    for source, table in _table_paths(kind, project_dir):
        for row in _table_rows(table):
            if row.name == name:
                return _library_from_row(row, kind, source, project_dir)
    path = installed_dir(kind) / f"{name}{_SUFFIXES[kind]}"
    return Library(name, kind, path, "installed") if path.exists() else None


def list_all(
    kind: str, project_dir: Path | None = None
) -> tuple[list[Library], list[str]]:
    """Every library a project can refer to, plus unreadable-table messages.

    Entries hidden behind an earlier one with the same nickname are included
    with a problem, so exactly one entry per nickname can be usable.
    """
    if project_dir is not None:
        project_dir = find_project_dir(project_dir)
    libraries: list[Library] = []
    table_problems: list[str] = []
    seen: dict[str, str] = {}

    for source, table in _table_paths(kind, project_dir):
        try:
            rows = _table_rows(table)
        except ValueError as exc:
            table_problems.append(str(exc))
            continue
        for row in rows:
            lib = _library_from_row(row, kind, source, project_dir)
            if row.name in seen:
                lib = Library(lib.name, kind, lib.path, source, lib.type, lib.description,
                              f"hidden by the {seen[row.name]} table's entry of the same name")
            seen.setdefault(row.name, source)
            libraries.append(lib)

    directory = installed_dir(kind)
    if directory.is_dir():
        for path in sorted(directory.glob(f"*{_SUFFIXES[kind]}")):
            if path.stem not in seen:
                libraries.append(Library(path.stem, kind, path, "installed"))
    return libraries, table_problems


def missing_library_hint(kind: str, lib_id: str, project_dir: Path | None = None) -> str:
    """Explain why an item's library is unavailable; empty if the library is fine."""
    name = lib_id.partition(":")[0]
    try:
        lib = resolve_library(kind, name, project_dir)
    except ValueError as exc:
        return f" {exc}."
    if lib is None:
        return f" No {kind} library named {name!r} is configured or installed."
    if lib.problem:
        return f" The {lib.source} {kind} library table's entry {name!r} is unusable: {lib.problem}."
    return ""
