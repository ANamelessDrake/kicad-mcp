"""Turn kicad-cli's ERC and DRC JSON reports into filtered, countable results."""

from __future__ import annotations

import re
from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .sexp_parser import SexpList, SexpParseError, parse_file
from .types import Point

# Reported severities, most urgent first. Violations the user has excluded in
# KiCad count as "exclusion" whatever their original severity.
SEVERITIES = ("error", "warning", "exclusion")
CATEGORIES = ("violation", "unconnected", "parity")


@dataclass
class ViolationItem:
    """One of the objects a violation is about."""
    description: str
    uuid: str
    location: Point | None = None


@dataclass
class Violation:
    """An ERC or DRC violation. location is that of the first item."""
    severity: str
    message: str
    location: Point | None = None
    type: str = ""
    category: str = "violation"
    sheet: str | None = None  # sheet path, ERC only
    items: list[ViolationItem] = field(default_factory=list)


def _violation(raw: dict, category: str = "violation", sheet: str | None = None) -> Violation:
    items = [
        ViolationItem(
            description=item.get("description", ""), uuid=item.get("uuid", ""),
            location=Point(item["pos"].get("x", 0), item["pos"].get("y", 0))
            if "pos" in item else None,
        )
        for item in raw.get("items", [])
    ]
    return Violation(
        severity="exclusion" if raw.get("excluded") else raw.get("severity", "error"),
        message=raw.get("description", ""),
        location=items[0].location if items else None,
        type=raw.get("type", ""), category=category, sheet=sheet, items=items,
    )


def parse_drc(report: dict) -> list[Violation]:
    """All violations of a DRC report: rule violations, missing connections, parity."""
    return [
        _violation(raw, category)
        for key, category in (("violations", "violation"), ("unconnected_items", "unconnected"),
                              ("schematic_parity", "parity"))
        for raw in report.get(key, [])
    ]


def parse_erc(report: dict, schematic_path: str) -> list[Violation]:
    """All violations of an ERC report, with locations in mm."""
    violations = [
        _violation(raw, sheet=sheet.get("path"))
        for sheet in report.get("sheets", []) for raw in sheet.get("violations", [])
    ]
    scale = _erc_scale(report, violations, schematic_path)
    if scale != 1:
        for v in violations:
            for item in v.items:
                if item.location:
                    # Schematic units are 0.0001 mm; rounding removes float noise
                    item.location = Point(round(item.location.x * scale, 4),
                                          round(item.location.y * scale, 4))
                item.description = re.sub(
                    r"(length )([\d.]+)( mm)",
                    lambda m: f"{m[1]}{round(float(m[2]) * scale, 4):g}{m[3]}",
                    item.description)
            v.location = v.items[0].location if v.items else None
    return violations


def _erc_scale(report: dict, violations: list[Violation], schematic_path: str) -> int:
    """Factor that turns the report's lengths into mm.

    KiCad 8 converts ERC lengths with the PCB editor's internal units (1 nm)
    instead of the schematic's (100 nm), so they come out 100 times too small.
    Rather than rely on a version number, compare reported positions with
    where the same objects are in the schematic, and use whichever scale
    fits. The version only decides when no object can be found.
    """
    reported = {i.uuid: i.location for v in violations for i in v.items if i.location}
    if not reported:
        return 1
    error = {1: 0.0, 100: 0.0}
    for uuid, x, y in _object_positions(schematic_path):
        if uuid in reported:
            at = reported[uuid]
            for scale in error:
                error[scale] += abs(at.x * scale - x) + abs(at.y * scale - y)
    if error[1] == error[100]:
        return 100 if str(report.get("kicad_version", "")).startswith("8.") else 1
    return min(error, key=error.__getitem__)


def _object_positions(schematic_path: str) -> Iterator[tuple[str, float, float]]:
    """(uuid, x, y) of the objects on all sheets of a schematic.

    Pins get the position of their symbol: near enough to tell a factor 100.
    """
    queue, seen = deque([Path(schematic_path)]), set()
    while queue:
        path = queue.popleft().resolve()
        if path in seen:
            continue
        seen.add(path)
        try:
            root = parse_file(str(path))
        except (OSError, UnicodeDecodeError, SexpParseError):
            continue
        for node in root.children:
            if not isinstance(node, SexpList) or node.tag == "lib_symbols":
                continue
            if node.tag == "sheet":
                for prop in node.find_all("property"):
                    if len(prop.children) > 2 and prop.children[1] in ("Sheetfile", "Sheet file"):
                        queue.append(path.parent / str(prop.children[2]))
            pts = node.find("pts")
            at = node.find("at") or (pts and pts.find("xy"))
            if not at or len(at.children) < 3:
                continue
            x, y = float(at.children[1]), float(at.children[2])
            for owner in (node, *node.find_all("pin")):
                uuid = owner.find_value("uuid")
                if uuid is not None:
                    yield str(uuid), x, y


def summarize(
    violations: list[Violation],
    severity: str | None = None,
    types: list[str] | None = None,
    category: str | None = None,
    limit: int = 100,
) -> dict:
    """Filter and shorten a list of violations for output, most severe first.

    counts always covers every violation. limit 0 means no limit.
    Raises ValueError for an unknown severity or category, or a negative limit.
    """
    if severity is not None and severity not in SEVERITIES:
        raise ValueError(f"Unknown severity {severity!r}; use one of: {', '.join(SEVERITIES)}.")
    if category is not None and category not in CATEGORIES:
        raise ValueError(f"Unknown category {category!r}; use one of: {', '.join(CATEGORIES)}.")
    if limit < 0:
        raise ValueError("limit must be 0 (no limit) or positive.")

    matching = [
        v for v in violations
        if (severity is None or v.severity == severity)
        and (not types or v.type in types)
        and (category is None or v.category == category)
    ]
    matching.sort(key=lambda v: SEVERITIES.index(v.severity) if v.severity in SEVERITIES else 0)
    shown = matching[:limit] if limit else matching
    return {
        "violations": [asdict(v) for v in shown],
        "count": len(violations),
        "matching": len(matching),
        "returned": len(shown),
        "truncated": len(shown) < len(matching),
        "counts": {
            "by_severity": dict(Counter(v.severity for v in violations).most_common()),
            "by_type": dict(Counter(v.type for v in violations).most_common()),
            "by_category": dict(Counter(v.category for v in violations).most_common()),
        },
    }
