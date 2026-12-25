"""Schematic items other than symbols: labels, texts, title block, moving wires."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from . import validate, wiring
from .guard import SCHEMATIC, edits
from .hierarchy import node_uuid
from .schematic import (
    _all_pins,
    _draw_wires,
    _insert_item,
    _label_justify,
    _load,
    _open_wiring,
    _read_at,
    _snap,
    _wire_path,
)
from .sexp_parser import SexpList, escape_sexp_string as esc, parse, write_file

LABEL_SHAPES = ("input", "output", "bidirectional", "tri_state", "passive")
_LABEL_TAGS = ("label", "global_label", "hierarchical_label")
_TITLE_ORDER = ("title", "date", "rev", "company")


def check_shape(shape: str) -> str:
    if shape not in LABEL_SHAPES:
        raise ValueError(f"Invalid shape {shape!r}; use one of {', '.join(LABEL_SHAPES)}.")
    return shape


# ── Labels ──────────────────────────────────────────────────────────────────


def hierarchical_label_node(
    name: str, x: float, y: float, rotation: float = 0, shape: str = "input"
) -> SexpList:
    rotation = validate.right_angle(rotation)
    return parse(
        f'(hierarchical_label "{esc(name)}" (shape {check_shape(shape)}) (at {x} {y} {rotation}) '
        f'(effects (font (size 1.27 1.27)) (justify {_label_justify(rotation)})) '
        f'(uuid "{uuid.uuid4()}"))'
    )


@edits(SCHEMATIC)
def add_hierarchical_label(
    file_path: str, name: str, x: float, y: float, rotation: float = 0,
    shape: str = "input", snap: bool = True,
) -> str:
    """Add a hierarchical label, which connects to the sheet pin of that name. Returns the UUID."""
    if not name:
        raise ValueError("A label needs a name.")
    node = hierarchical_label_node(name, _snap(x, snap, "x"), _snap(y, snap, "y"), rotation, shape)
    root = _load(file_path)
    _insert_item(root, node)
    write_file(file_path, root)
    return node_uuid(node)


@edits(SCHEMATIC)
def move_label(
    file_path: str, label_uuid: str, x: float | None = None, y: float | None = None,
    rotation: float | None = None, snap: bool = True,
) -> dict:
    """Move and/or rotate a local, global or hierarchical label.

    Returns {moved}, plus "open_ends" if a wire end was left without the label.
    """
    root = _load(file_path)
    label = next((n for tag in _LABEL_TAGS for n in root.find_all(tag)
                  if node_uuid(n) == label_uuid), None)
    if label is None:
        return {"moved": False}

    old_x, old_y, old_rotation = _read_at(label)
    new_x = old_x if x is None else _snap(x, snap, "x")
    new_y = old_y if y is None else _snap(y, snap, "y")
    angle = validate.right_angle(old_rotation if rotation is None else rotation)
    label.find("at").children = ["at", new_x, new_y, angle]
    if rotation is not None:
        _justify(label, _label_justify(angle))
    for prop in label.find_all("property"):  # a global label's hidden page references
        at = prop.find("at")
        if at is not None and len(at.children) >= 3:
            at.children[1:3] = [round(float(at.children[1]) + new_x - old_x, 4),
                                round(float(at.children[2]) + new_y - old_y, 4)]

    left = _open_wiring(root).open_ends([wiring.key(old_x, old_y)])
    write_file(file_path, root)
    return {"moved": True,
            **({"open_ends": [wiring.position(p) for p in left]} if left else {})}


def _justify(node: SexpList, side: str) -> None:
    """Set the horizontal justification of a text, keeping the vertical one."""
    effects = node.find("effects")
    if effects is None:
        effects = parse("(effects (font (size 1.27 1.27)))")
        node.append(effects)
    justify = effects.find("justify")
    if justify is None:
        justify = SexpList(["justify"])
        effects.append(justify)
    justify.children[1:] = [side, *(c for c in justify.children[1:] if c not in ("left", "right"))]


# ── Text and title block ────────────────────────────────────────────────────


@edits(SCHEMATIC)
def add_text(
    file_path: str, text: str, x: float, y: float, rotation: float = 0, size: float = 1.27
) -> str:
    """Add a text with its bottom left corner at a position. Returns the UUID."""
    if not text.strip():
        raise ValueError("The text is empty.")
    size = validate.size(size, "size")
    x = round(validate.coordinate(x, "x", validate.SCHEMATIC_LIMIT_MM), 4)
    y = round(validate.coordinate(y, "y", validate.SCHEMATIC_LIMIT_MM), 4)
    node = parse(
        f'(text "{esc(text)}" (exclude_from_sim no) (at {x} {y} {validate.right_angle(rotation)}) '
        f'(effects (font (size {size} {size})) (justify left bottom)) (uuid "{uuid.uuid4()}"))'
    )
    root = _load(file_path)
    _insert_item(root, node)
    write_file(file_path, root)
    return node_uuid(node)


@edits(SCHEMATIC)
def set_title_block(
    file_path: str, title: str | None = None, date: str | None = None, rev: str | None = None,
    company: str | None = None, comments: Mapping[int | str, str] | None = None,
) -> dict[str, str]:
    """Change title block fields; None keeps one and "" removes it.

    Args:
        comments: Comment number (1 to 9) to text.

    Returns every field now set, with comments as "comment1" and so on.
    """
    numbered: dict[int, str] = {}
    for number, text in (comments or {}).items():
        index = validate.count(number, "Comment number")
        if index > 9:
            raise ValueError(f"Comment number must be 1 to 9, not {index}.")
        numbered[index] = text

    root = _load(file_path)
    block = root.find("title_block") or SexpList(["title_block"])
    fields = {tag: str(block.find_value(tag)) for tag in _TITLE_ORDER
              if block.find_value(tag) is not None}
    notes = {int(n.children[1]): str(n.children[2]) for n in block.find_all("comment")
             if len(n.children) >= 3}
    for tag, value in zip(_TITLE_ORDER, (title, date, rev, company)):
        if value is not None:
            fields[tag] = value
    notes |= numbered

    nodes = [f'({tag} "{esc(fields[tag])}")' for tag in _TITLE_ORDER if fields.get(tag)]
    nodes += [f'(comment {i} "{esc(notes[i])}")' for i in sorted(notes) if notes[i]]
    new = parse(f"(title_block {' '.join(nodes)})")
    if root.find("title_block") is not None:
        index = next(i for i, c in enumerate(root.children) if c is block)
        root.children[index:index + 1] = [new] if nodes else []
    elif nodes:
        index = max(i for i, c in enumerate(root.children) if i == 0 or isinstance(c, SexpList)
                    and c.tag in ("version", "generator", "generator_version", "uuid", "paper"))
        root.children.insert(index + 1, new)
    write_file(file_path, root)
    return {**{tag: fields[tag] for tag in _TITLE_ORDER if fields.get(tag)},
            **{f"comment{i}": notes[i] for i in sorted(notes) if notes[i]}}


# ── Wires ───────────────────────────────────────────────────────────────────


@edits(SCHEMATIC)
def move_wire(
    file_path: str, wire_uuid: str, points: list[tuple[float, float]], snap: bool = True
) -> dict:
    """Redraw one wire segment along new points.

    The old segment's connections are undone as if it had been deleted, and
    the new one is connected as add_wires does. Returns {moved, uuids, pins},
    plus the same optional keys as add_wires; "open_ends" covers the old ends too.
    """
    path = _wire_path(points, snap)
    root = _load(file_path)
    node = next((w for w in root.find_all("wire") if node_uuid(w) == wire_uuid), None)
    if node is None:
        return {"moved": False}
    old_ends = [wiring.node_key(xy) for xy in node.find("pts").find_all("xy")]
    root.remove_child(node)
    before = _open_wiring(root, _all_pins(root))
    before.tidy(old_ends)

    result = _draw_wires(file_path, root, [path])
    left = _open_wiring(root).open_ends([*old_ends, path[0], path[-1]])
    write_file(file_path, root)

    result = {"moved": True, "uuids": result.pop("wires")[0], **result}
    result.pop("open_ends", None)
    if left:
        result["open_ends"] = [wiring.position(p) for p in left]
    if before.junctions_removed:
        result["junctions_removed"] = [wiring.position(p) for p in before.junctions_removed]
    return result
