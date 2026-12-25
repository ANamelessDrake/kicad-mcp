"""Build board outlines and cutouts as closed loops of Edge.Cuts shapes."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import geometry, validate
from .geometry import XY
from .sexp_parser import SexpList, parse


@dataclass
class Loop:
    """A closed loop: the shapes to put in the file, and points along it."""

    shapes: list[SexpList]
    points: list[XY]


def make_loop(
    points: Sequence[Sequence[float]] | None, corner_radius: float,
    circle: Sequence[float] | None, what: str,
) -> Loop:
    """Return a polygon with rounded corners, or a circle [center x, center y, radius]."""
    if (points is None) == (circle is None):
        raise ValueError(f"{what} needs either points or a circle.")
    if circle is not None:
        if isinstance(circle, str) or len(circle) != 3:
            raise ValueError(f"circle must be [center x, center y, radius], not {circle!r}.")
        if corner_radius:
            raise ValueError("A circle has no corners to round.")
        (x, y), = validate.points([circle[:2]], 1, "circle")
        radius = validate.size(circle[2], "radius")
        bodies = [f"gr_circle (center {x} {y}) (end {round(x + radius, 6)} {y})"]
    else:
        corners = validate.points(points, 3, what)
        validate.size(corner_radius, "corner_radius", allow_zero=True)
        bodies = [_piece(piece) for piece in geometry.round_corners(corners, corner_radius)]
    fill = "(fill none) " if circle is not None else ""
    shapes = [
        parse(f'({body} (stroke (width 0.05) (type default)) {fill}(layer "Edge.Cuts") '
              f'(uuid "{uuid.uuid4()}"))') for body in bodies
    ]
    return Loop(shapes, geometry.edge_loops(SexpList(["kicad_pcb", *shapes]))[0])


def _piece(points: tuple[XY, ...]) -> str:
    tags = ("start", "end") if len(points) == 2 else ("start", "mid", "end")
    return ("gr_line " if len(points) == 2 else "gr_arc ") + " ".join(
        f"({tag} {x} {y})" for tag, (x, y) in zip(tags, points))


def make_cutouts(
    cutouts: Sequence[Mapping[str, Any]], outline: list[XY], existing: Sequence[list[XY]] = ()
) -> list[Loop]:
    """Return openings, each {"points", "corner_radius"} or {"circle"}.

    Raises ValueError unless each is inside the outline and clear of the
    others and of the existing ones.
    """
    if not cutouts:
        return []
    loops: list[Loop] = []
    for i, entry in enumerate(
        validate.entries(cutouts, "cutout", {"points", "corner_radius", "circle"})
    ):
        with validate.numbered("cutout", i):
            loop = make_loop(
                entry.get("points"), entry.get("corner_radius", 0), entry.get("circle"), "It")
            if (geometry.crosses(loop.points, outline)
                    or not geometry.contains(outline, loop.points[0])):
                raise ValueError("it is not entirely inside the board outline.")
            for other in [*existing, *(done.points for done in loops)]:
                if (geometry.crosses(loop.points, other)
                        or geometry.contains(other, loop.points[0])
                        or geometry.contains(loop.points, other[0])):
                    raise ValueError("it overlaps another cutout.")
            loops.append(loop)
    return loops
