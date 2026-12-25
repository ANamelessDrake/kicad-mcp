"""Where to put footprints that are new on a board: packed by size, next to it."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .board_items import at_angle, xy
from .geometry import extent_points, rotate_local, shape_name
from .sexp_parser import SexpList

PART_GAP = 1.0  # mm between courtyards
GROUP_GAP = 5.0  # mm between groups, and between the parts and the board
PAGE_MARGIN = 10.0
_GRID = 0.5

# Landscape width and height in mm of the paper sizes KiCad knows
_PAPER = {
    "A5": (210, 148), "A4": (297, 210), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594),
    "A0": (1189, 841), "A": (279.4, 215.9), "B": (431.8, 279.4), "C": (558.8, 431.8),
    "D": (863.6, 558.8), "E": (1117.6, 863.6), "GERBER": (812.8, 812.8),
    "USLetter": (279.4, 215.9), "USLegal": (355.6, 215.9), "USLedger": (431.8, 279.4),
}


@dataclass(frozen=True)
class Box:
    """An axis-aligned rectangle in mm, y downwards."""

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


def bounds(points: Iterable[tuple[float, float]]) -> Box | None:
    """Smallest box around the points, or None if there are none."""
    pts = list(points)
    if not pts:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return Box(min(xs), min(ys), max(xs), max(ys))


def page_size(root: SexpList) -> tuple[float, float]:
    """Width and height of a board's drawing sheet in mm."""
    paper = root.find("paper")
    values = paper.children[1:] if paper else ["A4"]
    if str(values[0]) == "User" and len(values) >= 3:
        return float(values[1]), float(values[2])
    width, height = _PAPER.get(str(values[0]), _PAPER["A4"])
    return (height, width) if "portrait" in map(str, values) else (width, height)


# ── Size of a footprint ─────────────────────────────────────────────────────


def _square(center: tuple[float, float], half: float) -> list[tuple[float, float]]:
    return [(center[0] - half, center[1] - half), (center[0] + half, center[1] + half)]


def footprint_box(footprint: SexpList) -> Box:
    """Area a footprint needs around its origin, before its own rotation.

    That is its courtyard, or everything drawn and all pads if it has none.
    """
    shapes = [c for c in footprint.children if isinstance(c, SexpList) and shape_name(c)]
    courtyard = [s for s in shapes if str(s.find_value("layer")).endswith(".CrtYd")]
    points = [p for s in courtyard or shapes for p in extent_points(s)]
    if not courtyard:
        for pad in footprint.find_all("pad"):
            at, size = xy(pad.find("at")), xy(pad.find("size"))
            if at and size:
                points += _square(at, math.hypot(*size) / 2)
    return bounds(points) or Box(0, 0, 0, 0)


def placed_box(footprint: SexpList) -> Box:
    """Area a footprint covers on the board."""
    at = footprint.find("at")
    x, y = xy(at) or (0.0, 0.0)
    box = footprint_box(footprint)
    corners = (rotate_local(px, py, at_angle(at))
               for px in (box.x0, box.x1) for py in (box.y0, box.y1))
    return bounds((x + dx, y + dy) for dx, dy in corners)


# ── Packing ─────────────────────────────────────────────────────────────────


def _shelves(
    sizes: Sequence[tuple[float, float]], max_width: float, gap: float,
) -> tuple[list[tuple[float, float]], float, float]:
    """Place rectangles in rows no wider than max_width.

    Returns the top left corner of each, and the total width and height. A
    rectangle wider than max_width gets a row of its own.
    """
    corners: list[tuple[float, float]] = []
    x = y = row_height = total_width = 0.0
    for width, height in sizes:
        if x > 0 and x + width > max_width:
            x, y, row_height = 0.0, y + row_height + gap, 0.0
        corners.append((x, y))
        total_width = max(total_width, x + width)
        row_height = max(row_height, height)
        x += width + gap
    return corners, total_width, y + row_height


def _pack(groups: Sequence[Sequence[Box]], max_width: float) -> tuple[list[list[tuple[float, float]]], float, float]:
    """Pack each group into a compact block and the blocks into rows.

    Returns the corner of every box, by group, and the total size.
    """
    blocks = []
    for boxes in groups:
        order = sorted(range(len(boxes)), key=lambda i: -boxes[i].height)
        area = sum((b.width + PART_GAP) * (b.height + PART_GAP) for b in boxes)
        # Slightly wider than square, as rows are never filled completely
        width = min(max_width, max(1.3 * math.sqrt(area), max(b.width for b in boxes)))
        corners, w, h = _shelves([(boxes[i].width, boxes[i].height) for i in order], width, PART_GAP)
        by_index = dict(zip(order, corners))
        blocks.append(([by_index[i] for i in range(len(boxes))], w, h))
    origins, total_w, total_h = _shelves([(w, h) for _, w, h in blocks], max_width, GROUP_GAP)
    return [
        [(ox + x, oy + y) for x, y in corners]
        for (ox, oy), (corners, _, _) in zip(origins, blocks)
    ], total_w, total_h


def place_beside(
    groups: Sequence[Sequence[Box]], occupied: Box | None, page: tuple[float, float],
) -> tuple[list[list[tuple[float, float]]], bool]:
    """Positions for new footprints that overlap neither each other nor the board.

    Args:
        groups: footprint_box() of each new footprint, grouped by what belongs together.
        occupied: Area already in use (board outline and footprints), if any.
        page: Drawing sheet size.

    Returns the footprint origins in the same structure, and whether they all
    fit on the sheet. The first free side of the board that has room is used:
    right, below, left, above.
    """
    # Every origin is rounded up to the grid, so reserve one step per box
    padded = [[Box(b.x0, b.y0, b.x1 + _GRID, b.y1 + _GRID) for b in boxes] for boxes in groups]
    x0 = y0 = PAGE_MARGIN
    x1, y1 = page[0] - PAGE_MARGIN, page[1] - PAGE_MARGIN
    if occupied is None:
        regions = [Box(x0, y0, x1, y1)]
    else:
        o = occupied
        regions = [
            Box(max(o.x1 + GROUP_GAP, x0), y0, x1, y1),
            Box(x0, max(o.y1 + GROUP_GAP, y0), x1, y1),
            Box(x0, y0, min(o.x0 - GROUP_GAP, x1), y1),
            Box(x0, y0, x1, min(o.y0 - GROUP_GAP, y1)),
        ]
    for region in regions:
        if region.width <= 0 or region.height <= 0:
            continue
        corners, width, height = _pack(padded, region.width)
        if width <= region.width and height <= region.height:
            top = region.y0
            if occupied is not None and region is regions[0]:  # level with the board if possible
                top = max(region.y0, min(occupied.y0, region.y1 - height))
            return _origins(padded, corners, region.x0, top), True

    area = sum((b.width + GROUP_GAP) * (b.height + GROUP_GAP) for boxes in padded for b in boxes)
    corners, _, _ = _pack(padded, 1.5 * math.sqrt(area))
    left = regions[0].x0
    return _origins(padded, corners, left, occupied.y0 if occupied else y0), False


def _origins(
    groups: Sequence[Sequence[Box]], corners: Sequence[Sequence[tuple[float, float]]],
    left: float, top: float,
) -> list[list[tuple[float, float]]]:
    def snap(value: float) -> float:
        return math.ceil(round(value / _GRID, 6)) * _GRID

    return [
        [(snap(left + x - box.x0), snap(top + y - box.y0)) for box, (x, y) in zip(boxes, spots)]
        for boxes, spots in zip(groups, corners)
    ]
