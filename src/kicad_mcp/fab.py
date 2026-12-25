"""Manufacturers' limits as KiCad board constraints."""

from __future__ import annotations

from dataclasses import dataclass

from . import project


@dataclass(frozen=True)
class Preset:
    """Limits of one manufacturer for one kind of board, in mm."""

    description: str
    rules: dict[str, float]
    notes: str


# From https://jlcpcb.com/capabilities/pcb-capabilities, read on 2026-12-24.
# Holes and vias: 0.15 mm holes in 0.25 mm vias are possible, but holes under
# 0.2 mm and vias under 0.45 mm cost more, so these are the limits without
# surcharge. A via must be at least 0.1 mm wider than its hole.
_JLCPCB_COMMON = {
    "min_through_hole_diameter": 0.2,
    "min_via_diameter": 0.45,
    "min_via_annular_width": 0.05,
    "min_hole_to_hole": 0.2,
    "min_hole_clearance": 0.2,
    "min_copper_edge_clearance": 0.2,
    "min_silk_clearance": 0.15,
    "min_text_height": 1.0,
    "min_text_thickness": 0.15,
}
_JLCPCB_NOTES = (
    "Not covered, because KiCad has one value for vias and pads: plated pad holes need a ring of "
    "at least {ring} mm ({good} mm recommended), 0.45 mm to the next pad hole and 0.28 mm to "
    "tracks. Unplated holes must be at least 0.5 mm. V-cut edges need 0.4 mm to copper. "
    "Holes down to 0.15 mm in vias down to 0.25 mm are possible at extra cost."
)
PRESETS = {
    "jlcpcb-2layer": Preset(
        "JLCPCB, 1 or 2 layers, 1 oz copper, without surcharges",
        {"min_clearance": 0.1, "min_track_width": 0.1, **_JLCPCB_COMMON},
        _JLCPCB_NOTES.format(ring=0.18, good=0.25),
    ),
    "jlcpcb-4layer": Preset(
        "JLCPCB, 4 or more layers, 1 oz copper, without surcharges",
        {"min_clearance": 0.09, "min_track_width": 0.09, **_JLCPCB_COMMON},
        _JLCPCB_NOTES.format(ring=0.15, good=0.2),
    ),
}

# Net class setting and the constraint it must not go below
_CLASS_LIMITS = (("clearance", "min_clearance"), ("track_width", "min_track_width"),
                 ("via_diameter", "min_via_diameter"), ("via_drill", "min_through_hole_diameter"))


def get_preset(name: str) -> Preset:
    """Look a preset up; ValueError if there is none of that name."""
    if name not in PRESETS:
        raise ValueError(f"Unknown fab preset {name!r}; use one of {', '.join(PRESETS)}.")
    return PRESETS[name]


def apply_preset(path: str, name: str) -> dict:
    """Set a project's board constraints to a manufacturer's limits.

    Net classes are not changed; "net_classes_below_limits" lists the values
    in them that the manufacturer can't make.
    """
    preset = get_preset(name)
    rules = project.set_design_rules(path, preset.rules)
    below = [
        {"net_class": cls["name"], "setting": setting, "value": cls[setting],
         "minimum": preset.rules[rule]}
        for cls in project.list_net_classes(path)["classes"] for setting, rule in _CLASS_LIMITS
        if cls.get(setting) is not None and cls[setting] < preset.rules[rule]
    ]
    return {"preset": name, "description": preset.description, "rules": rules,
            "net_classes_below_limits": below, "notes": preset.notes}
