"""Hierarchical schematics: which sheets a design has, and each use's references.

A .kicad_sch file can be used by several sheet symbols, or several times by the
same one's parent. KiCad identifies each use by a path, "/<root uuid>/<sheet
uuid>/...", and stores a symbol's reference once per path in its (instances ...)
block. A symbol without an entry for a path shows its first entry, or else its
Reference property, so in a reused sheet two parts end up with one reference.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .guard import SCHEMATIC
from .sexp_parser import (
    QuotedString,
    SexpList,
    SexpParseError,
    escape_sexp_string as esc,
    parse,
    parse_file,
)

_REF_RE = re.compile(r"^(.*?)(\d+)$")


def node_uuid(node: SexpList) -> str:
    return str(node.find_value("uuid") or "")


def get_property(node: SexpList, name: str) -> str:
    """Value of a (property "name" "value" ...) child, or ""."""
    for prop in node.find_all("property"):
        if len(prop.children) >= 3 and str(prop.children[1]) == name:
            return str(prop.children[2])
    return ""


def split_reference(reference: str) -> tuple[str, int | None]:
    """Split "R12" into ("R", 12). An unannotated "R?" gives ("R", None)."""
    m = _REF_RE.match(reference)
    if m:
        return m.group(1), int(m.group(2))
    return reference.replace("?", ""), None


# ── Sheets ──────────────────────────────────────────────────────────────────


def sheet_name(sheet: SexpList) -> str:
    return get_property(sheet, "Sheetname") or get_property(sheet, "Sheet name")


def sheet_file(sheet: SexpList) -> str:
    """The sheet's file name as stored, relative to the parent's folder."""
    return get_property(sheet, "Sheetfile") or get_property(sheet, "Sheet file")


def real(path: str | Path) -> str:
    return os.path.realpath(path)


@dataclass(frozen=True)
class SheetUse:
    """One appearance of a schematic file in a design."""

    file: str  # real path
    path: str  # "/<root uuid>/<sheet uuid>..."
    name: str  # "/" for the root, "/Amp/" for a sheet named Amp


@dataclass
class Design:
    """A root schematic and every sheet below it, in the order KiCad stores them."""

    project: str  # name used in (instances (project ...))
    root_file: str
    uses: list[SheetUse] = field(default_factory=list)
    trees: dict[str, SexpList] = field(default_factory=dict)
    missing_files: list[str] = field(default_factory=list)

    def uses_of(self, file_path: str | Path) -> list[SheetUse]:
        target = real(file_path)
        return [use for use in self.uses if use.file == target]

    def symbols(self) -> Iterator[tuple[SheetUse, SexpList]]:
        """Every placed symbol once per use of its sheet."""
        for use in self.uses:
            for sym in self.trees[use.file].find_all("symbol"):
                yield use, sym

    def references(self) -> dict[str, list[tuple[SheetUse, SexpList]]]:
        """Reference to the symbols (one per unit and use) that carry it."""
        found: dict[str, list[tuple[SheetUse, SexpList]]] = {}
        for use, sym in self.symbols():
            found.setdefault(self.reference(sym, use), []).append((use, sym))
        return found

    def reference(self, sym: SexpList, use: SheetUse) -> str:
        return reference_at(sym, use.path, self.project)


def _load_design(root_file: str, project: str, trees: dict[str, SexpList]) -> Design:
    """Walk a root schematic's sheets. trees caches parsed files by real path."""
    design = Design(project, real(root_file))

    def tree(path: str) -> SexpList | None:
        if path not in trees:
            try:
                parsed = parse_file(path)
            except (OSError, UnicodeDecodeError, SexpParseError):
                return None
            if parsed.tag != SCHEMATIC.root_tag:
                return None
            trees[path] = parsed
        return trees[path]

    def walk(path: str, uuid_path: str, name: str, parents: tuple[str, ...]) -> None:
        node = tree(path)
        if node is None:
            design.missing_files.append(path)
            return
        design.trees[path] = node
        if not parents:
            uuid_path = f"/{node_uuid(node)}"
        design.uses.append(SheetUse(path, uuid_path, name))
        for sheet in node.find_all("sheet"):
            filename = sheet_file(sheet)
            child = real(Path(path).parent / filename)
            if filename and child != path and child not in parents:  # KiCad forbids loops
                walk(child, f"{uuid_path}/{node_uuid(sheet)}",
                     f"{name}{sheet_name(sheet)}/", (*parents, path))

    walk(design.root_file, "", "/", ())
    return design


def load_design_tree(root_file: str | Path) -> Design:
    """A schematic and the sheets below it, as if it were a root of its own."""
    return _load_design(str(root_file), Path(root_file).stem, {})


def find_designs(
    file_path: str | Path, tree: SexpList | None = None,
    others: Mapping[str, SexpList] | None = None,
) -> list[Design]:
    """The designs that use a schematic file; the file's own project comes first.

    Looks for a .kicad_pro in the file's folder and the two above whose root
    schematic is, or leads to, the file. Without a project, a schematic beside
    the file that uses it as a sheet counts as the root, and failing that the
    file itself does.

    Args:
        tree: The file's content if already parsed, so that references read
            through the design are those of the tree being edited.
        others: Further files already parsed, by real path; these need not
            exist on disk yet.
    """
    target = real(file_path)
    trees = dict(others or {})
    if tree is not None:
        trees[target] = tree

    def users(roots: Iterable[Path]) -> list[Design]:
        found = [_load_design(str(r), r.stem, trees) for r in roots]
        found = [d for d in found if d.uses_of(target)]
        return sorted(found, key=lambda d: d.root_file != target)

    for folder in list(Path(target).parents)[:3]:
        roots = [pro.with_suffix(SCHEMATIC.suffix) for pro in sorted(folder.glob("*.kicad_pro"))]
        designs = users(r for r in roots if r.exists() or real(r) == target)
        if designs:
            return designs

    beside = [p for p in sorted(Path(target).parent.glob(f"*{SCHEMATIC.suffix}"))
              if real(p) != target]
    designs = users(beside)
    # Only true roots: drop a sheet that is itself inside another candidate
    designs = [d for d in designs
               if not any(o is not d and o.uses_of(d.root_file) for o in designs)]
    if designs:
        return designs
    return [_load_design(target, Path(target).stem, trees)]


# ── References per use ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Entry:
    project: str
    path: str
    node: SexpList

    @property
    def reference(self) -> str:
        return str(self.node.find_value("reference") or "")


def _entries(sym: SexpList) -> list[_Entry]:
    instances = sym.find("instances")
    if instances is None:
        return []
    return [
        _Entry(str(proj.children[1]), str(path.children[1]), path)
        for proj in instances.find_all("project") if len(proj.children) >= 2
        for path in proj.find_all("path") if len(path.children) >= 2
    ]


def has_reference_at(sym: SexpList, path: str) -> bool:
    """Whether the symbol stores a reference for this use of its sheet."""
    return any(e.path == path for e in _entries(sym))


def reference_at(sym: SexpList, path: str, project: str = "") -> str:
    """The reference KiCad shows for a symbol in one use of its sheet."""
    entries = _entries(sym)
    matching = [e for e in entries if e.path == path]
    if matching:
        return next((e for e in matching if e.project == project), matching[-1]).reference
    return entries[0].reference if entries else get_property(sym, "Reference")


def set_reference_at(sym: SexpList, path: str, project: str, reference: str, unit: int) -> None:
    """Store a symbol's reference for one use of its sheet."""
    matching = [e for e in _entries(sym) if e.path == path]
    for entry in matching:
        node = entry.node.find("reference")
        if node is not None and len(node.children) >= 2:
            node.children[1] = QuotedString(reference)
        else:
            entry.node.append(parse(f'(reference "{esc(reference)}")'))
    if matching:
        return

    instances = sym.find("instances")
    if instances is None:
        instances = SexpList(["instances"])
        sym.append(instances)
    block = next((p for p in instances.find_all("project")
                  if len(p.children) >= 2 and str(p.children[1]) == project), None)
    if block is None:
        block = SexpList(["project", QuotedString(project)])
        instances.append(block)
    block.append(parse(
        f'(path "{esc(path)}" (reference "{esc(reference)}") (unit {unit}))'
    ))


def set_reference_property(sym: SexpList, reference: str) -> None:
    for prop in sym.find_all("property"):
        if len(prop.children) >= 3 and str(prop.children[1]) == "Reference":
            prop.children[2] = QuotedString(reference)
            return


class ReferencePool:
    """Hands out the lowest free number for each reference prefix in a design."""

    def __init__(self, references: Iterable[str]) -> None:
        self._used: dict[str, set[int]] = {}
        for reference in references:
            self.claim(reference)

    def claim(self, reference: str) -> None:
        prefix, num = split_reference(reference)
        if num is not None:
            self._used.setdefault(prefix, set()).add(num)

    def next(self, prefix: str) -> str:
        used = self._used.setdefault(prefix, set())
        num = 1
        while num in used:
            num += 1
        used.add(num)
        return f"{prefix}{num}"


def symbol_unit(sym: SexpList) -> int:
    unit = sym.find_value("unit")
    return unit if isinstance(unit, int) else 1


def symbol_lib_id(sym: SexpList) -> str:
    return str(sym.find_value("lib_id") or "")


class SheetReferences:
    """References in the designs that use one sheet, kept current while parts are added.

    Args:
        file_path: The schematic being edited.
        root: Its parsed content.
    """

    def __init__(self, file_path: str | Path, root: SexpList) -> None:
        self.folder = Path(file_path).parent
        self.designs = find_designs(file_path, root)
        self.uses = [design.uses_of(file_path) for design in self.designs]
        self._root = root
        self._taken: list[dict[str, dict[int, SheetUse]]] = []
        self._pools: list[ReferencePool] = []
        for design in self.designs:
            taken: dict[str, dict[int, SheetUse]] = {}
            for use, sym in design.symbols():
                taken.setdefault(design.reference(sym, use), {})[symbol_unit(sym)] = use
            self._taken.append(taken)
            self._pools.append(ReferencePool(taken))

    @property
    def main_use(self) -> SheetUse:
        return self.uses[0][0]

    def reference(self, sym: SexpList) -> str:
        """The symbol's reference in the first use of the sheet."""
        return self.designs[0].reference(sym, self.main_use)

    def all_references(self, sym: SexpList) -> list[tuple[SheetUse, str]]:
        """The symbol's reference in each use of the sheet, in its own project."""
        return [(use, self.designs[0].reference(sym, use)) for use in self.uses[0]]

    def find(self, reference: str) -> list[SexpList]:
        """The sheet's symbols that have this reference in any use of the sheet."""
        symbols = self._root.find_all("symbol")
        found = [
            sym for sym in symbols
            if any(design.reference(sym, use) == reference
                   for design, uses in zip(self.designs, self.uses) for use in uses)
        ]
        return found or [s for s in symbols if get_property(s, "Reference") == reference]

    def assign(self, sym: SexpList, reference: str) -> None:
        """Give a new symbol a reference in every use of the sheet.

        The first use gets the one asked for and each other use the next free
        number, or the number its other units already have there. Raises
        ValueError if the reference and unit are taken.
        """
        unit = symbol_unit(sym)
        siblings = [s for s in self.find(reference)
                    if s is not sym and symbol_lib_id(s) == symbol_lib_id(sym)]
        for i, (design, uses) in enumerate(zip(self.designs, self.uses)):
            taken, pool = self._taken[i], self._pools[i]
            for j, use in enumerate(uses):
                chosen = reference
                if "?" not in reference:
                    holder = taken.get(reference, {}).get(unit)
                    if holder is not None and i == j == 0:
                        raise ValueError(
                            f"Reference {reference!r} unit {unit} is already placed in the "
                            f"schematic, on sheet {holder.name}."
                        )
                    if holder is not None or j > 0:
                        chosen = next(
                            (r for r in (design.reference(s, use) for s in siblings)
                             if "?" not in r and unit not in taken.get(r, {})),
                            None,
                        ) or pool.next(split_reference(reference)[0])
                    taken.setdefault(chosen, {})[unit] = use
                    pool.claim(chosen)
                set_reference_at(sym, use.path, design.project, chosen, unit)
