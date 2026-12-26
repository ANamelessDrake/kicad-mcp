"""KiCad library lookup: index, search and load symbol and footprint libraries.

Which file a library nickname refers to is decided in libtables.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

from . import validate
from .libtables import (  # noqa: F401  (symbol_dir, footprint_dir are used by callers)
    Library,
    footprint_dir,
    list_all,
    resolve_library,
    symbol_dir,
)
from .sexp_parser import QuotedString, SexpList, SexpParseError, _unescape, parse, parse_file

DEFAULT_LIMIT = 100


# ── Index ───────────────────────────────────────────────────────────────────


class _Entry(NamedTuple):
    """An indexed library item.

    text is its lowercased description and keywords; offset is where a
    symbol's definition starts in its library file.
    """

    name: str
    text: str
    offset: int = 0


def _stamp(status: os.stat_result) -> tuple[int, int]:
    """Tells whether a file changed. Its time alone can miss a second change right after a first."""
    return status.st_mtime_ns, status.st_size


# Scans the text instead of parsing it: parsing every library on each search
# takes tens of seconds.
_SYMBOL_INDEX_RE = re.compile(
    r'\((?:(symbol|extends)\s+"((?:[^"\\]|\\.)*)"'
    r'|property\s+"(Description|ki_description|ki_keywords)"\s+"((?:[^"\\]|\\.)*)")'
)
_UNIT_SUFFIX_RE = re.compile(r"^(.*)_\d+_\d+$")


@lru_cache(maxsize=1024)
def _symbol_index(path: str, _stamp: tuple[int, int]) -> tuple[_Entry, ...]:
    """Top-level symbols in a .kicad_sym file.

    Unit sub-symbols ("NAME_1_1") are dropped when their parent NAME is in the
    same file. Derived symbols without a description use their parent's.
    """
    source = Path(path).read_text(encoding="utf-8", errors="replace")
    matches = [(m.start(), *m.groups()) for m in _SYMBOL_INDEX_RE.finditer(source)]
    names = {_unescape(value) for _, tag, value, _, _ in matches if tag == "symbol"}

    fields: dict[str, dict[str, str]] = {}
    offsets: dict[str, int] = {}
    current: dict[str, str] = {}
    for offset, tag, value, prop, prop_value in matches:
        if tag == "symbol":
            name = _unescape(value)
            unit = _UNIT_SUFFIX_RE.match(name)
            if not (unit and unit.group(1) in names):
                current = fields.setdefault(name, {})
                offsets.setdefault(name, offset)
        elif tag == "extends":
            current["extends"] = _unescape(value)
        elif prop_value:
            key = "keywords" if prop == "ki_keywords" else "description"
            current[key] = _unescape(prop_value)

    def inherited(name: str, key: str) -> str:
        visited: set[str] = set()
        while name in fields and name not in visited:
            if key in fields[name]:
                return fields[name][key]
            visited.add(name)
            name = fields[name].get("extends", "")
        return ""

    return tuple(
        _Entry(name, f"{inherited(name, 'description')} {inherited(name, 'keywords')}".lower(),
               offset)
        for name, offset in offsets.items()
    )


# The description and tags come first in a footprint file.
_FOOTPRINT_HEAD_BYTES = 4096
_FOOTPRINT_TEXT_RE = re.compile(r'\((?:descr|tags)\s+(?:"((?:[^"\\]|\\.)*)"|([^\s()"]+))')


@lru_cache(maxsize=65536)
def _footprint_entry(path: str, _stamp: tuple[int, int]) -> _Entry:
    with open(path, "rb") as f:
        head = f.read(_FOOTPRINT_HEAD_BYTES).decode("utf-8", errors="replace")
    words = [_unescape(quoted or bare) for quoted, bare in _FOOTPRINT_TEXT_RE.findall(head)]
    return _Entry(Path(path).stem, " ".join(words).lower())


def _entries(lib: Library) -> Iterable[_Entry]:
    try:
        if lib.kind == "symbol":
            return _symbol_index(str(lib.path), _stamp(lib.path.stat()))
        with os.scandir(lib.path) as files:
            return [
                _footprint_entry(f.path, _stamp(f.stat()))
                for f in files if f.name.endswith(".kicad_mod")
            ]
    except OSError:
        return ()


# ── Search ──────────────────────────────────────────────────────────────────


def _rank(query: str, terms: list[str], full_id: str, name: str, text: str) -> int | None:
    """How well an item matches (0 is best), or None if a term is missing."""
    if query in (name, full_id):
        return 0
    if name.startswith(query) or full_id.startswith(query):
        return 1
    if all(term in full_id for term in terms):
        starts_word = all(re.search(rf"(?<![a-z0-9]){re.escape(t)}", full_id) for t in terms)
        return 2 if starts_word else 3
    if all(term in full_id or term in text for term in terms):
        return 4
    return None


def search_library(
    kind: str, query: str, limit: int = DEFAULT_LIMIT, project_dir: Path | None = None
) -> dict:
    """Search the symbol or footprint libraries visible to a project.

    Every whitespace-separated term must occur, in any order and case, in the
    item's ID, description or keywords. Exact names come first, then names
    starting with the query, then matches in the ID, then in the text.

    Returns {"results": [ids], "total", "truncated", "problems"}; problems
    lists the project's own libraries that could not be searched.
    """
    limit = validate.count(limit, "limit")
    terms = query.lower().split()
    query = " ".join(terms)

    libraries, problems = list_all(kind, project_dir)
    found: list[tuple[int, bool, int, int, str]] = []
    for lib in libraries:
        if not lib.usable:
            if lib.source == "project":
                problems.append(f"{lib.name}: {lib.problem}")
            continue
        for entry in _entries(lib):
            full_id = f"{lib.name}:{entry.name}"
            rank = _rank(query, terms, full_id.lower(), entry.name.lower(), entry.text)
            if rank is not None:
                # Terms found early in the ID are its subject (R_0603_1608Metric
                # over R_0201_0603Metric) and shorter names the plainer variants.
                # Without a query, sort by ID.
                lowered = full_id.lower()
                position = sum(lowered.find(t) for t in terms) if rank in (2, 3) else 0
                length = len(entry.name) if terms else 0
                found.append((rank, lib.source != "project", position, length, full_id))
    found.sort()
    return {
        "results": [item[-1] for item in found[:limit]],
        "total": len(found),
        "truncated": len(found) > limit,
        "problems": problems,
    }


def list_library_symbols(
    query: str, limit: int = DEFAULT_LIMIT, project_dir: Path | None = None
) -> list[str]:
    """Matching symbol IDs such as "Device:R", best first. See search_library."""
    return search_library("symbol", query, limit, project_dir)["results"]


def list_library_footprints(
    query: str, limit: int = DEFAULT_LIMIT, project_dir: Path | None = None
) -> list[str]:
    """Matching footprint IDs such as "Resistor_SMD:R_0603_1608Metric", best first."""
    return search_library("footprint", query, limit, project_dir)["results"]


# ── Loading ─────────────────────────────────────────────────────────────────


_LIST_BOUNDARY_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[()]')


def _parse_list_at(text: str, start: int) -> SexpList:
    """Parse the single list that starts at an offset."""
    depth = 0
    for m in _LIST_BOUNDARY_RE.finditer(text, start):
        if m.group() == "(":
            depth += 1
        elif m.group() == ")":
            depth -= 1
            if depth == 0:
                return parse(text[start:m.end()])
    raise SexpParseError(f"Unterminated list at offset {start}")


# KiCad inherits these from the parent when the derived symbol's text is empty.
# Any other property overrides the parent's even when empty.
_INHERIT_IF_EMPTY = frozenset({
    "Reference", "Value", "Footprint", "Datasheet", "Description",
    "ki_description", "ki_keywords", "ki_fp_filters",
})


def _property_name(node: SexpList) -> str:
    return str(node.children[1]) if len(node.children) >= 2 else ""


def _merge_property(symbol: SexpList, prop: SexpList) -> None:
    """Apply a derived symbol's property to the flattened parent."""
    name = _property_name(prop)
    empty = len(prop.children) < 3 or not str(prop.children[2])
    last = 1
    for i, child in enumerate(symbol.children):
        if not isinstance(child, SexpList) or child.tag != "property":
            continue
        last = i
        if _property_name(child) == name:
            if not (empty and name in _INHERIT_IF_EMPTY):
                symbol.children[i] = prop
            return
    symbol.children.insert(last + 1, prop)


def _flatten(definition: Callable[[str], SexpList | None], name: str) -> SexpList | None:
    """A symbol merged with its whole (extends ...) chain; None if undefined.

    definition returns a new copy of the named symbol as written in the library.
    """
    symbol = definition(name)
    if symbol is None:
        return None
    chain = [symbol]
    visited = {name}
    while (parent_name := chain[-1].find_value("extends")) is not None:
        parent_name = str(parent_name)
        if parent_name in visited:
            raise ValueError(f"Symbol {name!r} extends itself through {parent_name!r}.")
        parent = definition(parent_name)
        if parent is None:
            raise ValueError(
                f"Symbol {name!r} extends {parent_name!r}, which is not in its library."
            )
        visited.add(parent_name)
        chain.append(parent)

    symbol = chain.pop()
    base_name = str(symbol.children[1])
    for derived in reversed(chain):
        for child in derived.children[2:]:
            if not isinstance(child, SexpList) or child.tag == "extends":
                continue
            if child.tag == "property":
                _merge_property(symbol, child)
                continue
            # Flags like (in_bom ...) the derived symbol sets itself
            inherited = symbol.find(child.tag or "")
            if inherited is not None and child.tag != "symbol":
                inherited.children = child.children
            else:
                symbol.children.append(child)

    symbol.children[1] = QuotedString(name)
    for sub in symbol.find_all("symbol"):
        sub_name = str(sub.children[1])
        if sub_name.startswith(base_name + "_"):
            sub.children[1] = QuotedString(name + sub_name[len(base_name):])
    return symbol


def load_symbol(
    lib_name: str, symbol_name: str, project_dir: Path | None = None
) -> SexpList | None:
    """Return a self-contained copy of a library symbol, or None if not found.

    Symbols defined with (extends "Parent") are merged with all their
    ancestors, matching how KiCad flattens derived symbols into a schematic's
    lib_symbols. With project_dir, the project's sym-lib-table applies.
    """
    lib = resolve_library("symbol", lib_name, project_dir)
    if lib is None or not lib.usable:
        return None
    # Only the symbols needed are parsed: the tree of one large library takes
    # 2 s and 300 MB, too much to build here or to keep in a cache.
    text = lib.path.read_text(encoding="utf-8")
    offsets = {e.name: e.offset for e in _symbol_index(str(lib.path), _stamp(lib.path.stat()))}

    def definition(name: str) -> SexpList | None:
        return _parse_list_at(text, offsets[name]) if name in offsets else None

    return _flatten(definition, symbol_name)


def load_footprint(lib_name: str, fp_name: str, project_dir: Path | None = None) -> SexpList | None:
    """Return a copy of a .kicad_mod footprint, or None if not found.

    With project_dir, the project's fp-lib-table applies.
    """
    lib = resolve_library("footprint", lib_name, project_dir)
    if lib is None or not lib.usable:
        return None
    path = lib.path / f"{fp_name}.kicad_mod"
    return parse_file(str(path)) if path.is_file() else None
