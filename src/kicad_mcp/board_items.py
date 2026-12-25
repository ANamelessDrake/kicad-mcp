"""Look up and measure items in a parsed .kicad_pcb tree.

Shared by the code that reads boards and the code that edits them.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Iterator

from .sexp_parser import SexpList

XY = tuple[float, float]


# ── Values ──────────────────────────────────────────────────────────────────


def value(node: SexpList, tag: str, default: str = "") -> str:
    """Return the first value of a child list as text."""
    child = node.find(tag)
    return str(child.children[1]) if child and len(child.children) >= 2 else default


def number(node: SexpList | None, tag: str) -> float | None:
    """Return the first value of a child list as a number, or None if it is missing."""
    child = node.find(tag) if node else None
    return float(child.children[1]) if child and len(child.children) >= 2 else None


def xy(node: SexpList | None) -> XY | None:
    """Return a node's first two values, e.g. of (start 1 2)."""
    if node is None or len(node.children) < 3:
        return None
    return float(node.children[1]), float(node.children[2])


def at_angle(at_node: SexpList | None) -> float:
    """Return the angle of an (at x y [angle]) node, 0 if it has none."""
    if at_node is None or len(at_node.children) < 4 or isinstance(at_node.children[3], str):
        return 0.0
    return float(at_node.children[3])


def words(node: SexpList | None) -> list[str]:
    """Return a node's plain values after its tag."""
    return [str(c) for c in node.children[1:] if not isinstance(c, SexpList)] if node else []


def flag(node: SexpList | None, name: str) -> bool:
    """Tell whether a yes/no option is on.

    KiCad 8 writes (locked yes); older versions wrote a bare locked, on its
    own or in parentheses.
    """
    if node is None:
        return False
    child = node.find(name)
    if child is not None:
        return words(child) in ([], ["yes"])
    return name in words(node)


def stroke_width(node: SexpList) -> float | None:
    """Return a graphic's line width: (stroke (width w)), or (width w) before KiCad 7."""
    stroke = node.find("stroke")
    return number(stroke if stroke else node, "width")


# ── UUIDs ───────────────────────────────────────────────────────────────────

NIL_UUID = str(uuid.UUID(int=0))


def uuid_node(node: SexpList) -> SexpList | None:
    """Return the node holding an item's UUID: (uuid ...), or (tstamp ...) before KiCad 8."""
    for tag in ("uuid", "tstamp"):
        child = node.find(tag)
        if child is not None and len(child.children) >= 2:
            return child
    return None


def item_uuid(node: SexpList) -> str:
    """Return an item's UUID as written in the file, "" if it has none."""
    child = uuid_node(node)
    return str(child.children[1]) if child else ""


def same_uuid_key(text: object) -> str:
    """Return a form in which two spellings of one UUID are equal.

    KiCad 5 used 8-digit timestamps, which KiCad 8 pads with zeros in front.
    """
    key = str(text).lower()
    return f"{NIL_UUID[:-8]}{key:0>8}" if re.fullmatch(r"[0-9a-f]{1,8}", key) else key


def describe(node: SexpList) -> str:
    """Describe an item briefly for an error message."""
    if node.tag == "footprint":
        where = xy(node.find("at"))
        return f"footprint {reference(node) or '(no reference)'} at {_point(where)}"
    layer = " ".join(words(node.find("layer") or node.find("layers")))
    points = [_point(p) for p in (xy(node.find(t)) for t in ("at", "start", "end")) if p]
    return " ".join(filter(None, [str(node.tag), f"at {' to '.join(points)}" if points else "",
                                  f"on {layer}" if layer else ""]))


def _point(p: XY | None) -> str:
    return f"({p[0]:g}, {p[1]:g})" if p else "an unknown position"


def walk(root: SexpList) -> Iterator[tuple[SexpList, SexpList]]:
    """Yield (parent, item) for every item with a UUID, in file order.

    The text inside a dimension is left out: KiCad gives it the dimension's
    own UUID because the two are one item.
    """
    for child in root.children:
        if isinstance(child, SexpList):
            if uuid_node(child) is not None:
                yield root, child
            if child.tag != "dimension":
                yield from walk(child)


def index_by_uuid(items: Iterable[SexpList]) -> dict[str, list[SexpList]]:
    """Group items by same_uuid_key, for looking many of them up."""
    index: dict[str, list[SexpList]] = {}
    for item in items:
        if text := item_uuid(item):
            index.setdefault(same_uuid_key(text), []).append(item)
    return index


def pick_by_uuid(items: Iterable[SexpList], target: str) -> SexpList | None:
    """Return the item with this UUID, None if there is none.

    Raises ValueError if several have it, rather than picking one of them.
    """
    return pick_from_index(index_by_uuid(items), target)


def pick_from_index(index: dict[str, list[SexpList]], target: str) -> SexpList | None:
    """Like pick_by_uuid, for an index made by index_by_uuid."""
    found = index.get(same_uuid_key(target), [])
    if len(found) > 1:
        listed = "; ".join(describe(i) for i in found[:5])
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        raise ValueError(
            f"UUID {target} is shared by {len(found)} items: {listed}{more}. Nothing was "
            "changed. Give each item its own UUID with pcb_repair_uuids, then read the "
            "board again."
        )
    return found[0] if found else None


# ── Footprints ──────────────────────────────────────────────────────────────


def reference(footprint: SexpList) -> str:
    """Return a footprint's reference designator."""
    return _text_field(footprint, "Reference")


def footprint_value(footprint: SexpList) -> str:
    """Return a footprint's value, e.g. "10K"."""
    return _text_field(footprint, "Value")


def _text_field(footprint: SexpList, name: str) -> str:
    # KiCad 7 and older store these as (fp_text reference "R1" ...)
    for tag, key in (("property", name), ("fp_text", name.lower())):
        for node in footprint.find_all(tag):
            if len(node.children) >= 3 and str(node.children[1]) == key:
                return str(node.children[2])
    return ""


def pick_footprint(root: SexpList, name: str) -> SexpList | None:
    """Return the footprint with this reference or, failing that, this UUID.

    Raises ValueError if several match, rather than picking one of them.
    """
    footprints = root.find_all("footprint")
    found = [fp for fp in footprints if reference(fp) == name]
    if not found:
        return pick_by_uuid(footprints, name)
    if len(found) > 1:
        listed = "; ".join(
            f"{item_uuid(fp) or 'no UUID'} at {_point(xy(fp.find('at')))}" for fp in found[:10]
        )
        raise ValueError(
            f"{len(found)} footprints have the reference {name!r}. Nothing was changed. Use "
            f"the UUID of the one you mean instead of the reference: {listed}."
        )
    return found[0]


# ── Layers ──────────────────────────────────────────────────────────────────


# KiCad's file format abbreviates these; its UI and kicad-cli also use the long form
_LONG_LAYER_NAMES = {
    "F.Silkscreen": "F.SilkS", "B.Silkscreen": "B.SilkS",
    "F.Courtyard": "F.CrtYd", "B.Courtyard": "B.CrtYd",
    "F.Adhesive": "F.Adhes", "B.Adhesive": "B.Adhes",
    "User.Drawings": "Dwgs.User", "User.Comments": "Cmts.User",
    "User.Eco1": "Eco1.User", "User.Eco2": "Eco2.User",
}


def layer_table(layers: SexpList | None) -> list[dict[str, str]]:
    """Return a board's (layers ...) list as {name, type, user_name}."""
    return [
        {"name": str(entry.children[1]),
         "type": str(entry.children[2]) if len(entry.children) >= 3 else "",
         "user_name": str(entry.children[3]) if len(entry.children) >= 4
         and not isinstance(entry.children[3], SexpList) else ""}
        for entry in (layers.children if layers else [])
        if isinstance(entry, SexpList) and len(entry.children) >= 2
    ]


def match_layers(enabled: dict[str, str], layers: Iterable[str]) -> list[str]:
    """Translate layer names to KiCad's canonical ones, dropping repeats.

    Accepts canonical names, KiCad's long names (F.Silkscreen) and names the
    user gave the layers of this board. enabled maps canonical to user names.
    Raises ValueError for anything else.
    """
    by_user_name = {user: name for name, user in enabled.items()}
    resolved = []
    for layer in layers:
        name = next((n for n in (layer, _LONG_LAYER_NAMES.get(layer), by_user_name.get(layer))
                     if n in enabled), None)
        if name is None:
            raise ValueError(
                f"Layer {layer!r} is not enabled on this board. Available: {', '.join(enabled)}")
        resolved.append(name)
    return list(dict.fromkeys(resolved))


def copper_layers(root: SexpList) -> list[str]:
    """Return the names of the enabled copper layers, front to back."""
    return [e["name"] for e in layer_table(root.find("layers")) if e["name"].endswith(".Cu")]


def item_layers(node: SexpList, copper: list[str]) -> list[str]:
    """Return the layers an item names, with *.Cu and F&B.Cu spelled out."""
    result: list[str] = []
    for name in words(node.find("layers") or node.find("layer")):
        if name == "*.Cu":
            result += copper
        elif name.startswith("F&B."):
            result += ["F" + name[3:], "B" + name[3:]]
        elif name.startswith("*."):
            result += ["F" + name[1:], "B" + name[1:]]
        elif name != "knockout":
            result.append(name)
    return list(dict.fromkeys(result))
