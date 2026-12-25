"""Draw a wire between two pins along a path that touches nothing else."""

from __future__ import annotations

import heapq
import itertools
from collections import defaultdict
from collections.abc import Iterable, Iterator
from math import hypot

from .guard import SCHEMATIC, edits
from .hierarchy import SheetReferences
from .schematic import (
    _all_pins,
    _draw_wires,
    _get_lib_symbol_pins,
    _find_lib_symbol,
    _load,
    _PlacedPin,
    _read_at,
    _resolve_extends,
    _sub_symbols,
    _symbol_body_style,
    _symbol_lib_id,
    _symbol_lib_key,
    _symbol_mirror,
    _symbol_unit,
    _transform_pin_to_schematic,
)
from .sexp_parser import SexpList, write_file
from .wiring import Key, Wiring, key, node_key, on_segment, position

_GRID = key(1.27, 0)[0]
_MARGIN = 20 * _GRID  # how far a path may leave the box around both pins
# Costs in grid steps: a longer path is better than a corner or a crossing
_CORNER_COST = 6
_CROSSING_COST = 4

Box = tuple[int, int, int, int]
_POINT_TAGS = ("start", "end", "mid", "center", "xy")
_ATTACHING_TAGS = ("label", "global_label", "hierarchical_label", "netclass_flag",
                   "directive_label", "junction", "no_connect")


# ── Obstacles ───────────────────────────────────────────────────────────────


def _body_points(node: SexpList) -> Iterator[tuple[float, float]]:
    """Points that span a symbol body's graphics, in the symbol's own coordinates."""
    if node.tag == "circle":
        center, radius = node.find("center"), node.find_value("radius")
        if center is not None and radius is not None:
            x, y = float(center.children[1]), float(center.children[2])
            yield x - float(radius), y - float(radius)
            yield x + float(radius), y + float(radius)
        return
    for child in node.children:
        if isinstance(child, SexpList):
            if child.tag in _POINT_TAGS and len(child.children) >= 3:
                yield float(child.children[1]), float(child.children[2])
            else:
                yield from _body_points(child)


def _symbol_shape(root: SexpList, sym: SexpList) -> tuple[Box | None, list[tuple[Key, Key]]]:
    """A symbol's body box and the lines of its pins, on the sheet."""
    lib_key = _symbol_lib_key(sym)
    lib_sym = _find_lib_symbol(root, lib_key)
    if lib_sym is None:
        return None, []
    x, y, rotation = _read_at(sym)
    mirror = _symbol_mirror(sym)

    def place(px: float, py: float) -> Key:
        return key(*_transform_pin_to_schematic(x, y, rotation, px, py, mirror))

    corners: list[Key] = []
    pins: list[tuple[Key, Key]] = []
    steps = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    for sub in _sub_symbols(
        _resolve_extends(root, lib_sym, lib_key), _symbol_unit(sym), _symbol_body_style(sym)
    ):
        for child in sub.children:
            if not isinstance(child, SexpList) or child.tag == "text":
                continue
            if child.tag != "pin":
                corners += [place(*p) for p in _body_points(child)]
                continue
            px, py, angle = _read_at(child)
            length = float(child.find_value("length") or 0)
            dx, dy = steps.get(int(angle) % 360, (0, 0))
            pins.append((place(px, py), place(px + dx * length, py + dy * length)))
    if not corners:
        return None, pins
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return (min(xs), min(ys), max(xs), max(ys)), pins


def _sheet_box(sheet: SexpList) -> Box:
    x, y = node_key(sheet.find("at"))
    width, height = node_key(sheet.find("size"))
    return x, y, x + width, y + height


class _Obstacles:
    """What a new wire on a sheet has to keep clear of.

    Points where something can connect are forbidden outright, corners may not
    lie on a wire, so that wires are only crossed, and bodies and pin lines are kept clear for looks.
    """

    def __init__(self, root: SexpList, pins: list[_PlacedPin]) -> None:
        self.wires: list[tuple[Key, Key]] = []
        for wire in root.find_all("wire") + root.find_all("bus"):
            ends = [node_key(xy) for xy in wire.find("pts").find_all("xy")]
            self.wires += list(zip(ends, ends[1:]))
        self.points: set[Key] = {p.point for p in pins}
        self.points |= {end for wire in self.wires for end in wire}
        for tag in _ATTACHING_TAGS:
            self.points |= {node_key(n.find("at")) for n in root.find_all(tag)}
        for entry in root.find_all("bus_entry"):
            at, size = node_key(entry.find("at")), node_key(entry.find("size"))
            self.points |= {at, (at[0] + size[0], at[1] + size[1])}
        self.boxes = [_sheet_box(sheet) for sheet in root.find_all("sheet")]
        self.pin_lines: list[tuple[Key, Key]] = []
        for sym in root.find_all("symbol"):
            box, lines = _symbol_shape(root, sym)
            self.pin_lines += [line for line in lines if line[0] != line[1]]
            if box is not None:
                self.boxes.append(box)


def _overlap(a: Key, b: Key, c: Key, d: Key) -> bool:
    """Whether a horizontal or vertical step a-b runs along part of the line c-d."""
    axis = 0 if a[1] == b[1] else 1
    if not (a[1 - axis] == b[1 - axis] == c[1 - axis] == d[1 - axis]):
        return False
    return min(max(a[axis], b[axis]), max(c[axis], d[axis])) > max(
        min(a[axis], b[axis]), min(c[axis], d[axis]))


class _LineIndex:
    """Line segments, looked up by the row or column they lie in."""

    def __init__(self, segments: Iterable[tuple[Key, Key]]) -> None:
        self._rows: dict[int, list[tuple[Key, Key]]] = defaultdict(list)
        self._columns: dict[int, list[tuple[Key, Key]]] = defaultdict(list)
        self._slanted: list[tuple[Key, Key]] = []
        for a, b in segments:
            if a[1] == b[1]:
                self._rows[a[1]].append((a, b))
            elif a[0] == b[0]:
                self._columns[a[0]].append((a, b))
            else:
                self._slanted.append((a, b))

    def through(self, p: Key) -> Iterator[tuple[Key, Key]]:
        """Segments that a point lies on."""
        near = (self._rows.get(p[1], ()), self._columns.get(p[0], ()), self._slanted)
        return (s for s in itertools.chain(*near) if on_segment(p, *s))

    def overlaps(self, a: Key, b: Key) -> bool:
        """Whether the step a-b runs along part of any of them."""
        same = self._rows.get(a[1], ()) if a[1] == b[1] else self._columns.get(a[0], ())
        return any(_overlap(a, b, *s) for s in same)


def _enters(a: Key, b: Key, box: Box) -> bool:
    """Whether a step a-b passes through the inside of a box."""
    return (min(a[0], b[0]) < box[2] and max(a[0], b[0]) > box[0]
            and min(a[1], b[1]) < box[3] and max(a[1], b[1]) > box[1])


# ── Path search ─────────────────────────────────────────────────────────────


def _lines(start: int, end: int, low: int, high: int) -> list[int]:
    """Coordinates a path may use: the grid through the start, and the end's own."""
    first = start - (start - low) // _GRID * _GRID
    return sorted({*range(first, high + 1, _GRID), end})


def find_path(start: Key, end: Key, obstacles: _Obstacles) -> list[Key] | None:
    """Cheapest path of horizontal and vertical steps, as its corner points."""
    low = [min(start[i], end[i]) - _MARGIN for i in (0, 1)]
    high = [max(start[i], end[i]) + _MARGIN for i in (0, 1)]
    xs, ys = (_lines(start[i], end[i], low[i], high[i]) for i in (0, 1))
    at_x, at_y = {x: i for i, x in enumerate(xs)}, {y: i for i, y in enumerate(ys)}

    def near(a: Key, b: Key) -> bool:
        return all(min(a[i], b[i]) <= high[i] and max(a[i], b[i]) >= low[i] for i in (0, 1))

    wires = _LineIndex(w for w in obstacles.wires if near(*w))
    pin_lines = _LineIndex(w for w in obstacles.pin_lines if near(*w))
    # A pin inside its own symbol's outline could not be reached otherwise
    boxes = [b for b in obstacles.boxes if near((b[0], b[1]), (b[2], b[3]))
             and not any(_enters(p, p, b) for p in (start, end))]
    columns: dict[int, list[Key]] = defaultdict(list)
    rows: dict[int, list[Key]] = defaultdict(list)
    for p in obstacles.points - {start, end}:
        if near(p, p):
            columns[p[0]].append(p)
            rows[p[1]].append(p)

    def on_pin_line(p: Key) -> bool:
        # Its tip is a connection point and handled as one
        return p not in (start, end) and any(p != tip for tip, _ in pin_lines.through(p))

    def step_allowed(a: Key, b: Key) -> bool:
        beside = rows.get(a[1], ()) if a[1] == b[1] else columns.get(a[0], ())
        return not (
            any(on_segment(p, a, b) for p in beside)
            or pin_lines.overlaps(a, b)
            or on_pin_line(a) or on_pin_line(b)
            or any(_enters(a, b, box) for box in boxes)
        )

    allowed: dict[tuple[Key, Key], bool] = {}
    crossings: dict[Key, bool] = {}

    def on_wire(p: Key) -> bool:
        if p not in crossings:
            crossings[p] = p not in (start, end) and any(wires.through(p))
        return crossings[p]

    def estimate(p: Key) -> float:
        return (abs(p[0] - end[0]) + abs(p[1] - end[1])) / _GRID

    order = itertools.count()
    queue = [(estimate(start), next(order), 0.0, start, (0, 0), None)]
    came: dict[tuple[Key, Key], tuple[Key, Key] | None] = {}
    while queue:
        _, _, cost, point, heading, previous = heapq.heappop(queue)
        state = (point, heading)
        if state in came:
            continue
        came[state] = previous
        if point == end:
            return _corners(state, came)
        ix, iy = at_x[point[0]], at_y[point[1]]
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if (dx, dy) == (-heading[0], -heading[1]):
                continue
            turning = heading not in ((0, 0), (dx, dy))
            # A corner on a wire would connect to it
            if turning and on_wire(point):
                continue
            jx, jy = ix + dx, iy + dy
            if not (0 <= jx < len(xs) and 0 <= jy < len(ys)):
                continue
            target = (xs[jx], ys[jy])
            step = (min(point, target), max(point, target))
            if step not in allowed:
                allowed[step] = step_allowed(*step)
            if not allowed[step]:
                continue
            new_cost = (cost + (abs(target[0] - point[0]) + abs(target[1] - point[1])) / _GRID
                        + _CORNER_COST * turning + _CROSSING_COST * on_wire(target))
            heapq.heappush(queue, (new_cost + estimate(target), next(order), new_cost, target,
                                   (dx, dy), state))
    return None


def _corners(state: tuple[Key, Key], came: dict) -> list[Key]:
    path = [state[0]]
    while came[state] is not None:
        previous = came[state]
        if came[previous] is None or previous[1] != state[1]:
            path.append(previous[0])
        state = previous
    return path[::-1]


# ── Pins ────────────────────────────────────────────────────────────────────


def find_pin(
    root: SexpList, pins: Iterable[_PlacedPin], references: SheetReferences,
    reference: str, pin: str,
) -> _PlacedPin:
    """A placed symbol's pin by number, or by name if only one has it."""
    symbols = references.find(reference)
    if not symbols:
        raise ValueError(f"No symbol with reference {reference!r} on this sheet.")
    owned = [p for p in pins if any(p.owner is s for s in symbols)]
    named: list[_PlacedPin] = []
    for sym in symbols:
        numbers = {p["pin_number"] for p in _get_lib_symbol_pins(
            root, _symbol_lib_key(sym), _symbol_unit(sym), _symbol_body_style(sym))
            if p["pin_name"] == pin}
        named += [p for p in owned if p.owner is sym and p.number in numbers]
    found = [p for p in owned if p.number == pin] or named
    if not found:
        raise ValueError(
            f"{reference} ({_symbol_lib_id(symbols[0])}) has no pin {pin!r} on this sheet; "
            f"it has {sorted({p.number for p in owned})}."
        )
    if len({p.point for p in found}) > 1:
        raise ValueError(
            f"{reference} has several pins {pin!r}: give one of the numbers "
            f"{sorted(p.number for p in found)}."
        )
    return found[0]


def _joined_by_wires(root: SexpList, start: Key, end: Key) -> bool:
    """Whether wires already lead from one point to the other."""
    wires = Wiring(root, {})
    seen, pending = {start}, [start]
    while pending:
        for seg in wires.ends_at("wire", point := pending.pop()):
            other = seg.other(point)
            if other not in seen:
                seen.add(other)
                pending.append(other)
    return end in seen


@edits(SCHEMATIC)
def connect_pins(file_path: str, ref1: str, pin1: str, ref2: str, pin2: str) -> dict:
    """Draw a wire between two pins that touches no other pin, wire end or label.

    The path has only horizontal and vertical parts, may cross wires, and goes
    around symbols and sheets.

    Returns {connected: True, points, uuids}, both empty if wires already join the
    pins, or, if there is no such path,
    {connected: False, reason, suggested_labels: [{x, y, rotation}]}: a net
    label of the same name at both places connects the pins without a wire.
    """
    root = _load(file_path)
    pins = _all_pins(root)
    references = SheetReferences(file_path, root)
    first = find_pin(root, pins, references, ref1, pin1)
    second = find_pin(root, pins, references, ref2, pin2)
    if first.point == second.point:
        raise ValueError(f"{ref1} pin {pin1} and {ref2} pin {pin2} are at the same point, "
                         "so they are already connected.")

    if _joined_by_wires(root, first.point, second.point):
        return {"connected": True, "points": [], "uuids": []}
    path = find_path(first.point, second.point, _Obstacles(root, pins))
    if path is None:
        return {
            "connected": False,
            "reason": "Every path between the pins would touch another pin, wire end or label, "
                      "or run through a symbol or sheet.",
            "suggested_labels": [_label_place(root, p) for p in (first, second)],
        }
    result = _draw_wires(file_path, root, [path])
    write_file(file_path, root)
    result.pop("pins")
    return {"connected": True, "points": [list(position(p).values()) for p in path],
            "uuids": result.pop("wires")[0], **result}


def _label_place(root: SexpList, pin: _PlacedPin) -> dict:
    """Position and rotation of a label at a pin, reading away from the symbol."""
    x, y, _ = _read_at(pin.owner)
    center = key(x, y)
    _, lines = _symbol_shape(root, pin.owner)
    base = next((b for tip, b in lines if tip == pin.point and tip != b), center)
    dx, dy = pin.point[0] - base[0], pin.point[1] - base[1]
    if hypot(dx, dy) == 0:
        rotation = 0
    elif abs(dx) >= abs(dy):
        rotation = 0 if dx > 0 else 180
    else:
        rotation = 270 if dy > 0 else 90
    return {**position(pin.point), "rotation": rotation}
