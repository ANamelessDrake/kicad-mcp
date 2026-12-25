"""Checks on tool arguments, so bad values never reach a design file.

KiCad refuses to load a board with a "nan" in it, and silently changes or
accepts other impossible values, so these are rejected before writing.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

# KiCad stores coordinates as 32-bit integers, 1 nm units on boards and 100 nm
# in schematics, and silently clamps anything larger.
BOARD_LIMIT_MM = 2147.0
SCHEMATIC_LIMIT_MM = 214748.0

_SMALLEST_SIZE_MM = 1e-6


def number(value: Any, name: str) -> float:
    """Return value if it is a finite number (or text spelling one)."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, not {value!r}.")
    return value


def coordinate(value: Any, name: str, limit: float = BOARD_LIMIT_MM) -> float:
    """Return a position in mm that KiCad can represent."""
    value = number(value, name)
    if abs(value) > limit:
        raise ValueError(f"{name} is {value} mm, outside KiCad's range of +/-{limit:g} mm.")
    return value


def size(value: Any, name: str, allow_zero: bool = False) -> float:
    """Return a dimension in mm that is greater than zero, or also zero if allowed."""
    value = coordinate(value, name)
    if allow_zero and value == 0:
        return value
    if value < _SMALLEST_SIZE_MM:
        raise ValueError(f"{name} must be greater than 0 mm, not {value}.")
    return value


def drilled(outer: Any, drill: Any, outer_name: str, drill_name: str = "drill") -> None:
    """Check a drilled pad or via: the hole must be smaller than the copper."""
    if size(drill, drill_name) >= size(outer, outer_name):
        raise ValueError(
            f"{drill_name} ({drill} mm) must be smaller than {outer_name} ({outer} mm)."
        )


def count(value: Any, name: str, minimum: int = 1) -> int:
    """Return a whole number no smaller than minimum."""
    value = number(value, name)
    if value != int(value) or value < minimum:
        raise ValueError(f"{name} must be a whole number >= {minimum}, not {value}.")
    return int(value)


def points(
    values: Any, minimum: int, what: str, limit: float = BOARD_LIMIT_MM
) -> list[tuple[float, float]]:
    """Return values as (x, y) tuples, checking there are at least minimum of them."""
    result: list[tuple[float, float]] = []
    for i, point in enumerate(values):
        if not isinstance(point, Sequence) or isinstance(point, str) or len(point) != 2:
            raise ValueError(f"Point {i} must be an [x, y] pair, not {point!r}.")
        result.append((
            coordinate(point[0], f"Point {i} x", limit),
            coordinate(point[1], f"Point {i} y", limit),
        ))
    if len(result) < minimum:
        raise ValueError(f"{what} needs at least {minimum} points.")
    return result


def field(item: Any, key: str, what: str) -> Any:
    """Return item[key], naming the item in the error if it is missing."""
    if not isinstance(item, Mapping) or key not in item:
        raise ValueError(f"{what} needs {key!r}, got {item!r}.")
    return item[key]


def right_angle(rotation: Any) -> int:
    """Normalize a schematic rotation to 0, 90, 180 or 270, the values KiCad writes.

    KiCad can't load a symbol at any other angle, including -90 and 360.
    """
    angle = number(rotation, "rotation") % 360
    if angle not in (0, 90, 180, 270):
        raise ValueError(f"rotation must be a multiple of 90 degrees, not {rotation}.")
    return int(angle)


def entries(values: Any, what: str, allowed: set[str]) -> list[dict[str, Any]]:
    """Return a list of objects as dicts, checking that they hold no misspelled keys."""
    if isinstance(values, (str, Mapping)) or not values:
        raise ValueError(f"Give a list of at least one {what}.")
    for i, entry in enumerate(values):
        with numbered(what, i):
            if not isinstance(entry, Mapping):
                raise ValueError(f"expected an object, got {entry!r}.")
            if unknown := set(entry) - allowed:
                raise ValueError(
                    f"unknown keys {sorted(unknown)}; use {', '.join(sorted(allowed))}.")
    return [dict(entry) for entry in values]


@contextlib.contextmanager
def numbered(what: str, index: int) -> Iterator[None]:
    """Name the entry being handled in any ValueError raised inside the block."""
    try:
        yield
    except ValueError as e:
        raise ValueError(f"{what.capitalize()} {index}: {e}") from e
