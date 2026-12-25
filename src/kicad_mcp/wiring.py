"""Wire connections: splitting wires at junctions, junction dots, loose ends.

What kicad-cli 8 connects (checked against its netlists):

- Wires connect where their ends coincide, with each other and with pins. A
  wire end or a pin on the middle of a wire does not connect, and a junction dot
  there makes no difference: the wire has to be split at that point.
- Labels and sheet pins do attach to the middle of a wire.
- Wires that only cross never connect.

KiCad's editor splits wires and adds a dot wherever three or more things meet
while it draws, so files it saves always hold split wires. The functions here do
the same for the points an edit touches, and leave every other point alone.
"""

from __future__ import annotations

import copy
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import gcd

from .sexp_parser import QuotedString, SexpList, parse

# A position in KiCad's internal schematic units (100 nm), so that points
# compare exactly.
Key = tuple[int, int]
_UNITS_PER_MM = 10000

_LAYERS = ("wire", "bus")
_LABELS = ("label", "global_label", "hierarchical_label", "netclass_flag", "directive_label")

# Top-level nodes that follow all drawable items.
TRAILER_TAGS = ("sheet_instances", "symbol_instances", "embedded_fonts")


def insert_item(root: SexpList, node: SexpList) -> None:
    """Insert a drawable item before the trailing instance blocks, or at the end."""
    for i, child in enumerate(root.children):
        if isinstance(child, SexpList) and child.tag in TRAILER_TAGS:
            root.children.insert(i, node)
            return
    root.children.append(node)


def key(x: float, y: float) -> Key:
    return round(x * _UNITS_PER_MM), round(y * _UNITS_PER_MM)


def position(point: Key) -> dict[str, float]:
    return {"x": point[0] / _UNITS_PER_MM, "y": point[1] / _UNITS_PER_MM}


def node_key(node: SexpList | None) -> Key | None:
    """Position held by an (at ...), (xy ...) or (size ...) node."""
    if node is None or len(node.children) < 3:
        return None
    return key(float(node.children[1]), float(node.children[2]))


def _direction(start: Key, end: Key) -> Key:
    dx, dy = end[0] - start[0], end[1] - start[1]
    d = gcd(dx, dy) or 1
    return dx // d, dy // d


def on_segment(point: Key, a: Key, b: Key) -> bool:
    """Whether a point lies on a segment, ends included."""
    if (b[0] - a[0]) * (point[1] - a[1]) != (b[1] - a[1]) * (point[0] - a[0]):
        return False
    return min(a[0], b[0]) <= point[0] <= max(a[0], b[0]) and (
        min(a[1], b[1]) <= point[1] <= max(a[1], b[1])
    )


@dataclass(eq=False)
class Segment:
    """One (wire ...) or (bus ...) node; KiCad 8 gives each exactly two points."""

    node: SexpList
    layer: str
    a: Key
    b: Key

    @property
    def uuid(self) -> str:
        return str(self.node.find_value("uuid") or "")

    def other(self, end: Key) -> Key:
        return self.b if end == self.a else self.a

    def set_ends(self, a: Key, b: Key) -> None:
        self.a, self.b = a, b
        for xy, end in zip(self.node.find("pts").find_all("xy"), (a, b)):
            if node_key(xy) != end:
                where = position(end)
                xy.children[1:] = [where["x"], where["y"]]


def new_segment(a: Key, b: Key, layer: str = "wire") -> SexpList:
    start, end = position(a), position(b)
    return parse(
        f"({layer} (pts (xy {start['x']} {start['y']}) (xy {end['x']} {end['y']})) "
        f'(stroke (width 0) (type default)) (uuid "{uuid.uuid4()}"))'
    )


def new_junction(point: Key) -> SexpList:
    where = position(point)
    return parse(
        f"(junction (at {where['x']} {where['y']}) (diameter 0) (color 0 0 0 0) "
        f'(uuid "{uuid.uuid4()}"))'
    )


class Wiring:
    """The wires, buses and junctions of one schematic, kept in step with its tree.

    Args:
        root: The schematic. Changes are made directly in it.
        pins: Position of every symbol and sheet pin, mapped to the ids of the
            items that have a pin there.
    """

    def __init__(self, root: SexpList, pins: Mapping[Key, set[int]]) -> None:
        self.root = root
        self.pins = pins
        self.segments: list[Segment] = []
        self.junctions: dict[Key, SexpList] = {}
        self.junctions_added: list[Key] = []
        self.junctions_removed: list[Key] = []
        self.split_count = 0
        self._ends: dict[tuple[str, Key], list[Segment]] = defaultdict(list)
        self._entry_ends: dict[Key, int] = defaultdict(int)
        self._labels: set[Key] = set()
        self._pieces: dict[int, list[Segment]] = {}
        for node in root.children:
            if isinstance(node, SexpList):
                self._index(node)

    def _index(self, node: SexpList) -> None:
        if node.tag in _LAYERS:
            pts = node.find("pts")
            ends = [node_key(xy) for xy in pts.find_all("xy")] if pts is not None else []
            if len(ends) == 2 and None not in ends:
                self._add(Segment(node, node.tag, ends[0], ends[1]))
        elif node.tag == "junction":
            at = node_key(node.find("at"))
            if at is not None:
                self.junctions[at] = node
        elif node.tag == "bus_entry":
            at, size = node_key(node.find("at")), node_key(node.find("size"))
            if at is not None and size is not None:
                self._entry_ends[at] += 1
                self._entry_ends[at[0] + size[0], at[1] + size[1]] += 1
        elif node.tag in _LABELS or node.tag == "no_connect":
            at = node_key(node.find("at"))
            if at is not None:
                self._labels.add(at)

    def _add(self, seg: Segment) -> None:
        self.segments.append(seg)
        self._link(seg)

    def _link(self, seg: Segment) -> None:
        for end in {seg.a, seg.b}:
            self._ends[seg.layer, end].append(seg)

    def _unlink(self, seg: Segment) -> None:
        for end in {seg.a, seg.b}:
            self._ends[seg.layer, end].remove(seg)

    def _reshape(self, seg: Segment, a: Key, b: Key) -> None:
        self._unlink(seg)
        seg.set_ends(a, b)
        self._link(seg)

    def _delete(self, seg: Segment) -> None:
        self._unlink(seg)
        self.segments.remove(seg)
        self.root.remove_child(seg.node)

    # ── Queries ──

    def ends_at(self, layer: str, point: Key) -> list[Segment]:
        return self._ends.get((layer, point), [])

    def passing(self, layer: str, point: Key) -> list[Segment]:
        """Segments with the point strictly inside them."""
        return [s for s in self.segments
                if s.layer == layer and point not in (s.a, s.b) and on_segment(point, s.a, s.b)]

    def _attached(self, layer: str, point: Key) -> int:
        """Pins and bus entries that end at the point. KiCad never counts pins on a bus."""
        return self._entry_ends.get(point, 0) + (
            len(self.pins.get(point, ())) if layer == "wire" else 0
        )

    def _exits(self, layer: str, point: Key, through: bool = False) -> int:
        """How many ways lead away from a point, KiCad's measure for a junction.

        through also counts wires that pass over the point.
        """
        directions = {_direction(point, s.other(point)) for s in self.ends_at(layer, point)}
        if through:
            for seg in self.passing(layer, point):
                directions |= {_direction(point, seg.a), _direction(point, seg.b)}
        return len(directions) + self._attached(layer, point)

    def things_at(self, point: Key, pins: bool = True) -> int:
        """How many wires, bus entries and labels, and pins, are at a point."""
        count = sum(len(self.ends_at(layer, point)) + len(self.passing(layer, point))
                    for layer in _LAYERS)
        count += self._entry_ends.get(point, 0) + (point in self._labels)
        return count + (len(self.pins.get(point, ())) if pins else 0)

    def connection_points(self) -> set[Key]:
        """Every point where something ends."""
        ends = {point for (_, point), segs in self._ends.items() if segs}
        return ends | set(self.pins) | set(self._entry_ends)

    def open_ends(self, points: Iterable[Key]) -> list[Key]:
        """Those of the points where one wire ends without touching anything."""
        return [
            p for p in dict.fromkeys(points)
            if sum(len(self.ends_at(layer, p)) for layer in _LAYERS) == 1
            and not self.pins.get(p) and not self._entry_ends.get(p) and p not in self._labels
        ]

    def surviving(self, node: SexpList) -> list[str]:
        """UUIDs of the segments that now make up a wire added earlier."""
        return list(dict.fromkeys(s.uuid for s in self._pieces[id(node)]))

    # ── Edits ──

    def add_wire(self, a: Key, b: Key, layer: str = "wire") -> SexpList:
        """Draw a wire. Call connect() with touched_by() once all are drawn."""
        node = new_segment(a, b, layer)
        insert_item(self.root, node)
        seg = Segment(node, layer, a, b)
        self._add(seg)
        self._pieces[id(node)] = [seg]
        return node

    def touched_by(self, ends: Iterable[tuple[Key, Key]]) -> list[Key]:
        """Points where new wires between these ends may need a connection."""
        ends = list(ends)
        return sorted(p for p in self.connection_points()
                      if any(on_segment(p, a, b) for a, b in ends))

    def connect(self, points: Iterable[Key]) -> None:
        """Connect whatever ends at the points to the wires that pass through."""
        points = list(dict.fromkeys(points))
        for layer in _LAYERS:
            for point in points:
                if self.ends_at(layer, point) or self._attached(layer, point):
                    for seg in self.passing(layer, point):
                        self._split(seg, point)
        self._drop_duplicates(points)
        for point in points:
            if point not in self.junctions and any(
                self._exits(layer, point) >= 3 for layer in _LAYERS
            ):
                self._place_junction(point)

    def join(self, point: Key) -> None:
        """Connect everything at a point, crossing wires included."""
        for layer in _LAYERS:
            for seg in self.passing(layer, point):
                self._split(seg, point)
        self._drop_duplicates([point])
        if point not in self.junctions:
            self._place_junction(point)

    def _place_junction(self, point: Key) -> None:
        node = new_junction(point)
        self.junctions[point] = node
        self.junctions_added.append(point)
        insert_item(self.root, node)

    def tidy(self, points: Iterable[Key]) -> None:
        """Remove junctions that no longer join three things, like KiCad's editor."""
        for point in dict.fromkeys(points):
            if point in self.junctions and all(
                self._exits(layer, point, through=True) < 3 for layer in _LAYERS
            ):
                self.root.remove_child(self.junctions.pop(point))
                self.junctions_removed.append(point)
                self.merge_at(point)

    def merge_at(self, point: Key) -> None:
        """Rejoin wires that continue straight through a point without a pin."""
        if self.pins.get(point) or self._entry_ends.get(point):
            return
        for layer in _LAYERS:
            by_direction = {_direction(point, s.other(point)): s
                            for s in self.ends_at(layer, point)}
            while by_direction:
                (dx, dy), seg = by_direction.popitem()
                opposite = by_direction.pop((-dx, -dy), None)
                if opposite is not None:
                    keep, drop = sorted((seg, opposite), key=self.segments.index)
                    far = drop.other(point)
                    self._delete(drop)
                    self._reshape(keep, *((far, keep.b) if keep.a == point else (keep.a, far)))

    def _split(self, seg: Segment, point: Key) -> None:
        self.split_count += 1
        node = copy.deepcopy(seg.node)
        uuid_node = node.find("uuid")
        if uuid_node is not None:
            uuid_node.children[1:] = [QuotedString(uuid.uuid4())]
        rest = Segment(node, seg.layer, seg.a, seg.b)
        rest.set_ends(point, seg.b)
        self._reshape(seg, seg.a, point)
        index = next(i for i, c in enumerate(self.root.children) if c is seg.node)
        self.root.children.insert(index + 1, node)
        self._add(rest)
        for pieces in self._pieces.values():
            if seg in pieces:
                pieces.append(rest)

    def _drop_duplicates(self, points: Iterable[Key]) -> None:
        """Remove wires that splitting left lying exactly on top of another."""
        added = {id(node_seg) for segs in self._pieces.values() for node_seg in segs}
        for layer in _LAYERS:
            for point in points:
                kept: dict[Key, Segment] = {}
                # Wires that were there before come first, so they are the ones kept
                for seg in sorted(self.ends_at(layer, point), key=lambda s: id(s) in added):
                    first = kept.setdefault(seg.other(point), seg)
                    if first is not seg:
                        self._delete(seg)
                        for pieces in self._pieces.values():
                            pieces[:] = [first if s is seg else s for s in pieces]
