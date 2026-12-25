"""Geometry of the shapes in boards and footprints: points, arcs, outlines.

Coordinates are in mm with Y down, as in KiCad's files.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from functools import partial

from .board_items import XY, at_angle, number, value, xy
from .sexp_parser import SexpList


# ── Points ──────────────────────────────────────────────────────────────────


def rotate_local(x: float, y: float, angle: float) -> XY:
    """Rotate a footprint-local offset by a KiCad angle (counterclockwise on screen, Y down)."""
    rad = math.radians(angle)
    c, s = math.cos(rad), math.sin(rad)
    return x * c + y * s, -x * s + y * c


def to_board(fp_x: float, fp_y: float, fp_rot: float, x: float, y: float) -> XY:
    """Convert a footprint-local point to board coordinates."""
    dx, dy = rotate_local(x, y, fp_rot)
    return round(fp_x + dx, 6), round(fp_y + dy, 6)


def polygon_area(points: list[XY]) -> float:
    return abs(sum(
        x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1])
    )) / 2


def contains(polygon: list[XY], point: XY) -> bool:
    """Tell whether a point is inside a polygon (even-odd rule)."""
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def crosses(a: list[XY], b: list[XY]) -> bool:
    """Tell whether the edges of two closed polygons cross or touch."""
    def side(p: XY, q: XY, r: XY) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def between(p: XY, q: XY, r: XY) -> bool:
        return min(p[0], q[0]) <= r[0] <= max(p[0], q[0]) and (
            min(p[1], q[1]) <= r[1] <= max(p[1], q[1]))

    for p, q in zip(a, a[1:] + a[:1]):
        for r, s in zip(b, b[1:] + b[:1]):
            d1, d2, d3, d4 = side(p, q, r), side(p, q, s), side(r, s, p), side(r, s, q)
            if d1 * d2 < 0 and d3 * d4 < 0:
                return True
            touching = ((d1, p, q, r), (d2, p, q, s), (d3, r, s, p), (d4, r, s, q))
            if any(d == 0 and between(u, v, w) for d, u, v, w in touching):
                return True
    return False


def round_corners(corners: list[XY], radius: float) -> list[tuple[XY, ...]]:
    """Return a closed polygon as (start, end) lines and (start, mid, end) corner arcs.

    Raises ValueError if the radius doesn't fit between two corners.
    """
    corners = [p for p, before in zip(corners, corners[-1:] + corners[:-1]) if p != before]
    if len(corners) < 3:
        raise ValueError("An outline needs at least 3 different points.")
    cuts = [_corner(a, b, c, radius) for a, b, c in
            zip(corners[-1:] + corners[:-1], corners, corners[1:] + corners[:1])]
    pieces: list[tuple[XY, ...]] = []
    for i, (a, b) in enumerate(zip(corners, corners[1:] + corners[:1])):
        after = cuts[(i + 1) % len(cuts)]
        used, length = cuts[i][0] + after[0], math.dist(a, b)
        if used > length + 1e-6:
            raise ValueError(
                f"corner_radius {radius:g} mm is too large for the {length:g} mm edge from "
                f"({a[0]:g}, {a[1]:g}) to ({b[0]:g}, {b[1]:g}); at most about "
                f"{radius * length / used:.3g} mm fits.")
        if len(cuts[i][1]) == 3:
            pieces.append(cuts[i][1])
        if math.dist(cuts[i][1][-1], after[1][0]) > 1e-6:
            pieces.append((cuts[i][1][-1], after[1][0]))
    return pieces


def _corner(a: XY, b: XY, c: XY, radius: float) -> tuple[float, tuple[XY, ...]]:
    """Return how much of each edge rounding corner b uses up, and the arc's three points."""
    u = (a[0] - b[0]) / math.dist(a, b), (a[1] - b[1]) / math.dist(a, b)
    v = (c[0] - b[0]) / math.dist(c, b), (c[1] - b[1]) / math.dist(c, b)
    half = math.atan2(abs(u[0] * v[1] - u[1] * v[0]), u[0] * v[0] + u[1] * v[1]) / 2
    if not radius or half > math.pi / 2 - 1e-6:  # sharp, or not a corner at all
        return 0.0, (b,)
    if half < 1e-6:
        raise ValueError(f"The outline turns back on itself at ({b[0]:g}, {b[1]:g}).")
    cut = radius / math.tan(half)
    middle = radius / math.sin(half) - radius  # from the corner to the middle of the arc
    along = (u[0] + v[0], u[1] + v[1])
    size = math.hypot(*along)

    def point(direction: XY, distance: float) -> XY:
        return (round(b[0] + direction[0] * distance, 6), round(b[1] + direction[1] * distance, 6))

    return cut, (point(u, cut), point((along[0] / size, along[1] / size), middle), point(v, cut))


# ── Arcs and curves ─────────────────────────────────────────────────────────


def arc_circle(start: XY, mid: XY, end: XY) -> tuple[XY, float, float, float] | None:
    """Return the center, radius, first angle and signed sweep (radians) of an arc.

    The arc is a full circle if start and end are the same point. Returns None
    if the three points are in line.
    """
    if start == end:
        center = (start[0] + mid[0]) / 2, (start[1] + mid[1]) / 2
        return center, math.dist(start, center), _angle(center, start), math.tau
    ax, ay = start[0] - end[0], start[1] - end[1]
    bx, by = mid[0] - end[0], mid[1] - end[1]
    d = 2 * (ax * by - ay * bx)
    if abs(d) < 1e-12:
        return None
    aa, bb = ax * ax + ay * ay, bx * bx + by * by
    center = end[0] + (by * aa - ay * bb) / d, end[1] + (ax * bb - bx * aa) / d
    first = _angle(center, start)
    to_mid = (_angle(center, mid) - first) % math.tau
    to_end = (_angle(center, end) - first) % math.tau
    sweep = to_end if to_mid <= to_end else to_end - math.tau
    return center, math.dist(start, center), first, sweep


def _angle(center: XY, point: XY) -> float:
    return math.atan2(point[1] - center[1], point[0] - center[0])


def arc_points(start: XY, mid: XY, end: XY, tolerance: float = 0.05) -> list[XY]:
    """Return points along an arc, both ends included, no further than tolerance mm off it."""
    circle = arc_circle(start, mid, end)
    if circle is None:
        return [start, mid, end]
    center, radius, first, sweep = circle
    step = 2 * math.acos(max(1 - tolerance / radius, 0.7)) if radius else math.tau
    count = max(2, math.ceil(abs(sweep) / step))
    between = [_on_circle(center, radius, first + sweep * i / count) for i in range(1, count)]
    return [start, *((round(x, 6), round(y, 6)) for x, y in between), end]


def arc_extent(start: XY, mid: XY, end: XY) -> list[XY]:
    """Return points that span the exact bounding box of an arc."""
    circle = arc_circle(start, mid, end)
    if circle is None:
        return [start, mid, end]
    center, radius, first, sweep = circle
    quarters = (0, math.pi / 2, math.pi, -math.pi / 2)
    passed = [a for a in quarters
              if (a - first if sweep > 0 else first - a) % math.tau <= abs(sweep)]
    return [start, end, *(_on_circle(center, radius, a) for a in passed)]


def _on_circle(center: XY, radius: float, angle: float) -> XY:
    return center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)


def _bezier_points(p: list[XY], count: int) -> list[XY]:
    def at(t: float) -> XY:
        weights = ((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3)
        return (round(sum(w * q[0] for w, q in zip(weights, p)), 6),
                round(sum(w * q[1] for w, q in zip(weights, p)), 6))

    return [p[0], *(at(i / count) for i in range(1, count)), p[3]]


def arc_ends(node: SexpList) -> tuple[XY, XY, XY] | None:
    """Return an arc's start, middle and end point."""
    start, mid, end = (xy(node.find(tag)) for tag in ("start", "mid", "end"))
    if start and end and mid is None and (angle := number(node, "angle")) is not None:
        # KiCad 5: "start" is the center, "end" the first point; angle runs clockwise
        center, first = start, end
        dx, dy = first[0] - center[0], first[1] - center[1]
        turned = [rotate_local(dx, dy, -a) for a in (angle / 2, angle)]
        mid, end = ((round(center[0] + x, 6), round(center[1] + y, 6)) for x, y in turned)
        start = first
    return (start, mid, end) if start and mid and end else None


def point_list(
    node: SexpList | None, arc: Callable[[XY, XY, XY], list[XY]] = arc_points
) -> list[XY]:
    """Return the points of the (pts ...) in a node; arc turns the arcs in it into points."""
    pts = node.find("pts") if node else None
    points: list[XY] = []
    for child in pts.children if pts else []:
        if not isinstance(child, SexpList):
            continue
        if child.tag == "xy" and (point := xy(child)):
            points.append(point)
        elif child.tag == "arc" and (ends := arc_ends(child)):
            points += [p for p in arc(*ends) if not points or p != points[-1]]
    return points


# ── Drawn shapes ────────────────────────────────────────────────────────────

SHAPES = {
    "line": "line", "rect": "rect", "circle": "circle", "arc": "arc",
    "poly": "polygon", "curve": "curve",
}
"""Shape names by the part of the tag after gr_ (board) or fp_ (footprint)."""


def shape_name(node: SexpList) -> str | None:
    """Return the kind of a drawn shape, None if the node isn't one."""
    prefix, _, kind = str(node.tag).partition("_")
    return SHAPES.get(kind) if prefix in ("gr", "fp") else None


def trace_path(node: SexpList) -> tuple[list[XY], bool]:
    """Return the points along a drawn shape's edge, and whether it is a closed loop."""
    shape = shape_name(node)
    start, end = xy(node.find("start")), xy(node.find("end"))
    if shape == "line" and start and end:
        return [start, end], False
    if shape == "rect" and start and end:
        return [start, (end[0], start[1]), end, (start[0], end[1])], True
    if shape == "arc" and (ends := arc_ends(node)):
        return arc_points(*ends), False
    if shape == "circle" and (center := xy(node.find("center"))) and end:
        opposite = 2 * center[0] - end[0], 2 * center[1] - end[1]
        return arc_points(end, opposite, end)[:-1], True
    points = point_list(node)
    if shape == "polygon" and len(points) >= 3:
        return points, True
    if shape == "curve" and len(points) == 4:
        return _bezier_points(points, 16), False
    return [], False


def extent_points(node: SexpList) -> list[XY]:
    """Return points that span a drawn shape's bounding box, line width aside.

    Empty if the node isn't a drawn shape. Exact but for curves, which are
    sampled at 64 points.
    """
    shape = shape_name(node)
    center, end = xy(node.find("center")), xy(node.find("end"))
    if shape == "circle" and center and end:
        (x, y), r = center, math.dist(center, end)
        return [(x - r, y - r), (x + r, y - r), (x + r, y + r), (x - r, y + r)]
    if shape == "arc" and (ends := arc_ends(node)):
        return arc_extent(*ends)
    if shape in ("polygon", "curve"):
        points = point_list(node, arc_extent)
        return _bezier_points(points, 64) if shape == "curve" and len(points) == 4 else points
    return trace_path(node)[0]


# ── Board outline ───────────────────────────────────────────────────────────


def edge_shapes(root: SexpList) -> Iterator[tuple[SexpList, Callable[[XY], XY]]]:
    """Yield every shape on Edge.Cuts, those inside footprints included.

    Comes with the function that converts the shape's points to board coordinates.
    """
    for child in root.children:
        if not isinstance(child, SexpList):
            continue
        if child.tag == "footprint":
            at = child.find("at")
            place = partial(_placed, xy(at) or (0.0, 0.0), at_angle(at))
            for shape in child.children:
                if isinstance(shape, SexpList) and value(shape, "layer") == "Edge.Cuts":
                    yield shape, place
        elif value(child, "layer") == "Edge.Cuts":
            yield child, lambda point: point


def _placed(origin: XY, rotation: float, point: XY) -> XY:
    return to_board(*origin, rotation, *point)


def edge_loops(root: SexpList) -> list[list[XY]]:
    """Return the shapes on Edge.Cuts as point lists, largest area first.

    Lines, arcs and curves are chained end to end into closed loops;
    rectangles, circles and polygons are loops already. Curved edges become
    short lines.
    """
    loops: list[list[XY]] = []
    remaining: list[list[XY]] = []
    for shape, place in edge_shapes(root):
        points, closed = trace_path(shape)
        if points:
            (loops if closed else remaining).append([place(p) for p in points])

    def close(a: XY, b: XY) -> bool:
        return abs(a[0] - b[0]) < 1e-4 and abs(a[1] - b[1]) < 1e-4

    while remaining:
        chain = list(remaining.pop(0))
        turned = False
        while not close(chain[0], chain[-1]):
            for i, other in enumerate(remaining):
                if close(other[0], chain[-1]):
                    chain.extend(other[1:])
                elif close(other[-1], chain[-1]):
                    chain.extend(list(reversed(other))[1:])
                else:
                    continue
                remaining.pop(i)
                break
            else:
                if turned:
                    break  # nothing continues it at either end: an open outline
                chain.reverse()
                turned = True
        if len(chain) > 2 and close(chain[0], chain[-1]):
            chain.pop()
        loops.append(chain)
    return sorted(loops, key=lambda lp: (polygon_area(lp) if len(lp) >= 3 else 0, len(lp)),
                  reverse=True)
