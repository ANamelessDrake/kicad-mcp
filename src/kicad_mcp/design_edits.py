"""Edits that can reach several sheets of a design: annotation and renaming."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import guard
from .guard import SCHEMATIC
from .hierarchy import (
    Design,
    ReferencePool,
    SheetUse,
    find_designs,
    load_design_tree,
    get_property,
    has_reference_at,
    real,
    set_reference_at,
    set_reference_property,
    sheet_file,
    split_reference,
    symbol_lib_id,
    symbol_unit,
)
from .sexp_parser import QuotedString, SexpList, load_design, write_files


@dataclass
class _OpenDesigns:
    """The designs that use a file, locked, with a note of which files changed."""

    file: str
    designs: list[Design]
    changed: set[str] = field(default_factory=set)

    @property
    def files(self) -> set[str]:
        return {self.file} | {f for d in self.designs for f in d.trees}

    def save(self) -> dict:
        """Write the changed files, all or none. Returns {"files": [...]} if that is more than one file."""
        trees = {f: tree for d in self.designs for f, tree in d.trees.items()}
        write_files((path, trees[path]) for path in sorted(self.changed))
        return {"files": sorted(self.changed)} if self.changed - {self.file} else {}


@contextlib.contextmanager
def open_designs(
    file_path: str, operation: str, also: str | None = None
) -> Iterator[_OpenDesigns]:
    """Lock and read every file of the designs a schematic belongs to.

    also names a further schematic to lock, with the sheets below it; it need
    not exist.
    """
    guard.check_path(file_path, SCHEMATIC)
    locked = {real(file_path)}
    while True:
        with guard.file_lock(*locked, operation=operation):
            opened = _OpenDesigns(
                real(file_path), find_designs(file_path, load_design(file_path, SCHEMATIC))
            )
            needed = opened.files
            if also is not None:
                needed |= {real(also)} | set(load_design_tree(also).trees)
            if needed <= locked:
                yield opened
                return
        locked = needed  # lock them all, then read again


# ── Annotation ──────────────────────────────────────────────────────────────


def annotate(file_path: str, whole_design: bool = False) -> dict:
    """Assign reference designators to unannotated symbols (those with '?').

    Assigns the lowest numbers that are free in the whole design, separately
    for each use of a reused sheet. Units of a multi-unit part are packed
    together the way KiCad does: unannotated symbols with the same lib_id and
    value share a designator until one of their unit numbers repeats (U?A + U?B
    -> U1A + U1B). A symbol that stores no reference for one use of its sheet,
    which KiCad would show with a duplicate one, gets its own number there.

    Args:
        whole_design: Annotate every sheet, not only this file.

    Returns {"changes": {prefix: [assigned_refs]}}, plus "files" if other files
    were changed too.
    """
    with open_designs(file_path, "annotate") as opened:
        changes: dict[str, list[str]] = {}
        for i, design in enumerate(opened.designs):
            targets = {opened.file} if i or not whole_design else set(design.trees)
            number_symbols(design, targets, changes, opened.changed, main=i == 0)
        return {"changes": changes, **opened.save()}


def number_symbols(
    design: Design, targets: set[str], changes: dict[str, list[str]], changed: set[str],
    main: bool, only_missing: bool = False,
) -> None:
    """Number the symbols of the target files that need it, in each use of their sheet.

    Args:
        changes: Collects the references given out, by prefix.
        changed: Collects the files whose tree was changed.
        main: This is the files' own project, whose references KiCad shows.
        only_missing: Leave symbols with a "?" alone; only give a reference to
            those that have none for some use of their sheet.
    """
    placed = [(use, sym, design.reference(sym, use)) for use, sym in design.symbols()]
    pool = ReferencePool(ref for _, _, ref in placed)
    holders = {(ref, symbol_unit(sym)) for use, sym, ref in placed
               if has_reference_at(sym, use.path)}

    todo: list[tuple[SheetUse, SexpList, str]] = []
    for use, sym, ref in placed:
        if use.file not in targets:
            continue
        if "?" in ref:
            if only_missing:
                if not has_reference_at(sym, use.path):
                    changed.add(use.file)
                    set_reference_at(sym, use.path, design.project, ref, symbol_unit(sym))
                continue
            todo.append((use, sym, ref.replace("?", "")))
        elif not has_reference_at(sym, use.path):
            changed.add(use.file)
            if (ref, symbol_unit(sym)) in holders:
                todo.append((use, sym, split_reference(ref)[0]))
            else:
                holders.add((ref, symbol_unit(sym)))
                set_reference_at(sym, use.path, design.project, ref, symbol_unit(sym))

    # key -> list of (reference, units already taken)
    open_parts: dict[tuple[str, ...], list[tuple[str, set[int]]]] = {}
    for use, sym, prefix in todo:
        parts = open_parts.setdefault(
            (use.path, prefix, symbol_lib_id(sym), get_property(sym, "Value")), []
        )
        unit = symbol_unit(sym)
        part = next((p for p in parts if unit not in p[1]), None)
        if part is None:
            part = (pool.next(prefix), set())
            parts.append(part)
            changes.setdefault(prefix, []).append(part[0])
        part[1].add(unit)
        set_reference_at(sym, use.path, design.project, part[0], unit)
        if main and use == design.uses_of(use.file)[0]:
            set_reference_property(sym, part[0])
        changed.add(use.file)


def rename_reference(file_path: str, old: str, new: str) -> dict:
    """Give a part a new designator, on every sheet that holds one of its units.

    Other uses of a reused sheet keep their own references. Returns {updated:
    True, old_value, units} or {updated: False, error}, plus "files" if other
    files were changed too.
    """
    with open_designs(file_path, "rename_reference") as opened:
        design = opened.designs[0]
        references = design.references()
        holders = references.get(old, [])
        if not any(use.file == opened.file for use, _ in holders):
            return {"updated": False, "error": f"No symbol with reference {old!r}"}
        if new != old and "?" not in new and new in references:
            sheet = references[new][0][0].name
            return {"updated": False,
                    "error": f"Reference {new!r} is already in use on sheet {sheet}"}

        renamed: dict[int, str] = {}  # unit -> path it was renamed at
        for use, sym in sorted(holders, key=lambda h: h[0].file != opened.file):
            unit = symbol_unit(sym)
            # The same unit in another use is a duplicate, which keeps the old reference
            mine = renamed.setdefault(unit, use.path) == use.path
            set_reference_at(sym, use.path, design.project, new if mine else old, unit)
            if mine and get_property(sym, "Reference") == old:
                set_reference_property(sym, new)
            opened.changed.add(use.file)
        return {"updated": True, "old_value": old, "units": sorted(renamed),
                **opened.save()}


# ── Part flags ──────────────────────────────────────────────────────────────

FLAGS = ("dnp", "in_bom", "on_board", "exclude_from_sim")
# KiCad writes these before the symbol's uuid, in this order
_FLAG_ORDER = ("exclude_from_sim", "in_bom", "on_board", "dnp")


def _set_flag(sym: SexpList, tag: str, value: bool) -> None:
    text = "yes" if value else "no"
    node = sym.find(tag)
    if node is not None:
        node.children[1:] = [text]
        return
    before = {"lib_name", "lib_id", "at", "mirror", "unit", "body_style", "convert",
              *_FLAG_ORDER[:_FLAG_ORDER.index(tag)]}
    index = max(i for i, c in enumerate(sym.children)
                if i == 0 or isinstance(c, SexpList) and c.tag in before)
    sym.children.insert(index + 1, SexpList([tag, text]))


def set_part_flags(file_path: str, reference: str, **flags: bool | None) -> dict:
    """Set a part's DNP, BOM, board and simulation flags on all of its units.

    Args:
        flags: Any of FLAGS; None leaves one as it is.

    Returns {updated: True, units} or {updated: False, error}, plus "files" if
    other files were changed and "also_affects" with the references of the same
    symbol in other uses of a reused sheet, which share its flags.
    """
    wanted = {tag: flags[tag] for tag in FLAGS if flags.get(tag) is not None}
    if not wanted:
        raise ValueError(f"Give at least one of {', '.join(FLAGS)}.")
    with open_designs(file_path, "set_part_flags") as opened:
        design = opened.designs[0]
        holders = design.references().get(reference, [])
        if not any(use.file == opened.file for use, _ in holders):
            return {"updated": False, "error": f"No symbol with reference {reference!r}"}
        shared: set[str] = set()
        for use, sym in holders:
            for tag, value in wanted.items():
                _set_flag(sym, tag, value)
            opened.changed.add(use.file)
            shared |= {design.reference(sym, other) for other in design.uses_of(use.file)}
        result = {"updated": True, "units": sorted({symbol_unit(sym) for _, sym in holders}),
                  **opened.save()}
        if shared - {reference}:
            result["also_affects"] = sorted(shared - {reference})
        return result


# ── Labels ──────────────────────────────────────────────────────────────────


def _rename(nodes: Iterable[SexpList], old: str, new: str) -> int:
    count = 0
    for node in nodes:
        if len(node.children) >= 2 and str(node.children[1]) == old:
            node.children[1] = QuotedString(new)
            count += 1
    return count


def _sheets(design: Design) -> Iterator[tuple[str, SexpList, str]]:
    """(parent file, sheet symbol, child file) for every sheet, once per file."""
    for path, tree in design.trees.items():
        for sheet in tree.find_all("sheet"):
            yield path, sheet, real(Path(path).parent / sheet_file(sheet))


def rename_label(file_path: str, old_name: str, new_name: str) -> dict:
    """Rename labels and sheet pins matching old_name in a file, preserving UUIDs.

    Affects local, global and hierarchical labels and sheet pins. A sheet pin
    and the hierarchical label it connects to are renamed together, in the
    other file too, so the connection between the sheets stays.

    Returns {renamed: count}, plus "files" if other files were changed and
    "global_label_remains_in" with sheets that still use the old global name.
    """
    with open_designs(file_path, "rename_label") as opened:
        trees = {f: tree for d in opened.designs for f, tree in d.trees.items()}
        root = trees[opened.file]
        count = _rename(root.find_all("label"), old_name, new_name)
        global_count = _rename(root.find_all("global_label"), old_name, new_name)
        count += global_count

        # Files whose hierarchical label changes: this one, and the sheets below
        # it that have the pin. Every sheet symbol of such a file follows.
        sheets = [s for d in opened.designs for s in _sheets(d)]
        children = {child for parent, sheet, child in sheets if parent == opened.file
                    and any(str(p.children[1]) == old_name for p in sheet.find_all("pin"))}
        if any(str(lbl.children[1]) == old_name for lbl in root.find_all("hierarchical_label")):
            children.add(opened.file)
        if count:
            opened.changed.add(opened.file)
        for child in children & set(trees):
            renamed = _rename(trees[child].find_all("hierarchical_label"), old_name, new_name)
            if renamed:
                count += renamed
                opened.changed.add(child)
        for parent, sheet, child in sheets:
            if child in children:
                renamed = _rename(sheet.find_all("pin"), old_name, new_name)
                if renamed:
                    count += renamed
                    opened.changed.add(parent)

        result = {"renamed": count, **opened.save()}
        if global_count:
            remaining = sorted(f for f, tree in trees.items() if any(
                str(lbl.children[1]) == old_name for lbl in tree.find_all("global_label")))
            if remaining:
                result["global_label_remains_in"] = remaining
        return result
