"""Project-level settings: net classes, board design rules, custom DRC rules.

These live next to the board: net classes and constraints in the .kicad_pro
JSON, custom rules in the .kicad_dru text file.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from . import validate
from .guard import atomic_write_text, file_lock

_F = TypeVar("_F", bound=Callable[..., Any])

# Board constraints KiCad 8 stores under board.design_settings.rules, with the
# range it accepts (board_design_settings.cpp). A value outside it is ignored
# on load and the default used instead. All in mm except min_resolved_spokes.
_DESIGN_RULE_RANGES = {
    "min_clearance": (0, 25),
    "min_connection": (0, 100),
    "min_copper_edge_clearance": (-0.01, 25),  # -0.01 selects the KiCad 5 method
    "min_hole_clearance": (0, 100),
    "min_hole_to_hole": (0, 10),
    "min_microvia_diameter": (0, 10),
    "min_microvia_drill": (0, 10),
    "min_resolved_spokes": (0, 99),
    "min_silk_clearance": (0, 100),
    "min_text_height": (0, 100),
    "min_text_thickness": (0, 25),
    "min_through_hole_diameter": (0, 25),
    "min_track_width": (0, 25),
    "min_via_annular_width": (0, 25),
    "min_via_diameter": (0, 25),
    "solder_mask_to_copper_clearance": (0, 25),
}
DESIGN_RULE_KEYS = tuple(_DESIGN_RULE_RANGES)

_NET_CLASS_NUMBERS = ("clearance", "track_width", "via_diameter", "via_drill",
                      "diff_pair_width", "diff_pair_gap")


_PROJECT_FILE_SUFFIXES = (".kicad_pro", ".kicad_pcb", ".kicad_sch", ".kicad_dru")


def project_path(path: str) -> Path:
    """The .kicad_pro that belongs with a .kicad_pro, .kicad_pcb or .kicad_sch path."""
    p = Path(path)
    if p.suffix not in _PROJECT_FILE_SUFFIXES:
        raise ValueError(
            f"Not a project file: {p} (expected a .kicad_pro, .kicad_pcb or .kicad_sch path)."
        )
    return p if p.suffix == ".kicad_pro" else p.with_suffix(".kicad_pro")


def default_settings(name: str) -> dict:
    """Settings of a new project; KiCad uses its own defaults for all it doesn't find."""
    return {
        "board": {"design_settings": {"rules": {}}},
        "meta": {"filename": f"{name}.kicad_pro", "version": 1},
        "net_settings": {
            "classes": [{
                "bus_width": 12,
                "clearance": 0.2,
                "diff_pair_gap": 0.25,
                "diff_pair_via_gap": 0.25,
                "diff_pair_width": 0.2,
                "line_style": 0,
                "microvia_diameter": 0.3,
                "microvia_drill": 0.1,
                "name": "Default",
                "pcb_color": "rgba(0, 0, 0, 0.000)",
                "schematic_color": "rgba(0, 0, 0, 0.000)",
                "track_width": 0.2,
                "via_diameter": 0.6,
                "via_drill": 0.3,
                "wire_width": 6,
            }],
            "meta": {"version": 3},
            "netclass_patterns": [],
        },
        "text_variables": {},
    }


def _load(path: str) -> tuple[Path, dict]:
    """The project file's path and content, or default settings if the design has none yet."""
    pro = project_path(path)
    if not pro.exists():
        if any(pro.with_suffix(suffix).exists() for suffix in (".kicad_pcb", ".kicad_sch")):
            return pro, default_settings(pro.stem)
        raise FileNotFoundError(
            f"Project file not found: {pro}, and there is no board or schematic of that name.")
    data = json.loads(pro.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{pro} is not a KiCad project file.")
    return pro, data


def _locks_project(fn: _F) -> _F:
    """Hold the project's lock while fn(path, ...) reads, changes and writes its settings."""
    @functools.wraps(fn)
    def wrapper(path: str, *args: Any, **kwargs: Any) -> Any:
        with file_lock(project_path(path), operation=fn.__name__):
            return fn(path, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def _save(pro: Path, data: dict) -> None:
    # KiCad writes 2-space indented UTF-8 JSON with a trailing newline
    atomic_write_text(pro, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def list_net_classes(path: str) -> dict:
    """Net classes and the net-name patterns assigned to each."""
    _, data = _load(path)
    ns = data.get("net_settings", {})
    patterns = ns.get("netclass_patterns") or []
    return {
        "classes": [
            {k: c.get(k) for k in ("name", *_NET_CLASS_NUMBERS)} for c in ns.get("classes", [])
        ],
        "patterns": patterns,
    }


@_locks_project
def set_net_class(
    path: str,
    name: str,
    nets: list[str] | None = None,
    clearance: float | None = None,
    track_width: float | None = None,
    via_diameter: float | None = None,
    via_drill: float | None = None,
) -> dict:
    """Create or update a net class and assign nets to it.

    A new class starts as a copy of Default. Given nets are assigned by exact
    name pattern and removed from any other class's patterns. Passing nets
    replaces the class's previous pattern list; omitting it keeps it.
    """
    pro, data = _load(path)
    ns = data.setdefault("net_settings", {})
    classes = ns.setdefault("classes", [])
    cls = next((c for c in classes if c.get("name") == name), None)
    if cls is None:
        default = next((c for c in classes if c.get("name") == "Default"), {})
        cls = dict(default)
        cls["name"] = name
        classes.append(cls)
    for key, value in (("clearance", clearance), ("track_width", track_width),
                       ("via_diameter", via_diameter), ("via_drill", via_drill)):
        if value is not None:
            cls[key] = validate.size(value, key)
    if (cls.get("via_drill") or 0) >= (cls.get("via_diameter") or 0) > 0:
        raise ValueError("via_drill must be smaller than via_diameter")

    if nets is not None:
        if name == "Default":
            raise ValueError("Nets not matched by a pattern already use Default; assign them to another class.")
        wanted = set(nets)
        patterns = [
            p for p in (ns.get("netclass_patterns") or [])
            if p.get("netclass") != name and p.get("pattern") not in wanted
        ]
        patterns += [{"netclass": name, "pattern": n} for n in nets]
        ns["netclass_patterns"] = patterns

    _save(pro, data)
    return {
        "name": name,
        **{k: cls.get(k) for k in _NET_CLASS_NUMBERS},
        "nets": [p["pattern"] for p in ns.get("netclass_patterns") or [] if p.get("netclass") == name],
    }


def _check_design_rule(key: str, value: float) -> float:
    low, high = _DESIGN_RULE_RANGES[key]
    if key == "min_resolved_spokes":
        value = validate.count(value, key, minimum=0)
    elif not low <= validate.number(value, key):
        raise ValueError(f"{key} must be at least {low} mm, not {value}.")
    if value > high:
        raise ValueError(f"{key} is {value}, above KiCad's maximum of {high}.")
    return value


@_locks_project
def set_design_rules(path: str, rules: dict[str, float]) -> dict:
    """Update board-wide constraints (Board Setup > Constraints), in mm."""
    unknown = sorted(set(rules) - set(DESIGN_RULE_KEYS))
    if unknown:
        raise ValueError(f"Unknown rule(s) {unknown}; valid keys: {', '.join(DESIGN_RULE_KEYS)}")
    checked = {key: _check_design_rule(key, value) for key, value in rules.items()}
    pro, data = _load(path)
    current = data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    current.update(checked)
    _save(pro, data)
    return dict(current)


@_locks_project
def set_custom_rules(path: str, rules: str) -> str:
    """Write the project's custom DRC rules file (<project>.kicad_dru).

    rules is the body in KiCad's custom rule syntax, e.g.
    (rule "name" (condition "A.memberOfFootprint('U1')") (constraint hole_size (min 0.2mm))).
    Board constraints (project_set_design_rules) are hard floors: a rule can
    only relax a limit down to them, so lower the floor and add a rule that
    restores it for everything else.
    A "(version 1)" header is added if missing. Replaces the whole file.
    """
    text = rules.strip()
    depth = 0
    in_str = False
    for ch in text:
        if ch == '"':
            in_str = not in_str
        elif not in_str:
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth < 0:
                raise ValueError("Unbalanced parentheses in rules")
    if depth != 0 or in_str:
        raise ValueError("Unbalanced parentheses or quotes in rules")
    if not text.startswith("(version"):
        text = "(version 1)\n" + text
    pro = project_path(path)
    if not pro.exists() and not Path(path).exists():
        raise FileNotFoundError(f"Project file not found: {pro}")
    target = pro.with_suffix(".kicad_dru")
    atomic_write_text(target, text + "\n")
    return str(target)
