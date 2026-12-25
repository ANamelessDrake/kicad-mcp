"""Describe library symbols, footprints and libraries without placing anything."""

from __future__ import annotations

import re
from pathlib import Path

from . import library
from .geometry import extent_points
from .libtables import (
    KINDS,
    Library,
    config_dir,
    expand_path,
    find_project_dir,
    installed_dir,
    list_all,
    missing_library_hint,
    resolve_library,
)
from .sexp_parser import SexpList

def _split_id(lib_id: str) -> tuple[str, str]:
    lib_name, sep, name = lib_id.partition(":")
    if not (lib_name and sep and name):
        raise ValueError(f"{lib_id!r} is not a library ID; expected 'Library:Name'.")
    return lib_name, name


def _not_found(kind: str, lib_id: str, project_dir: Path | None) -> ValueError:
    message = f"{kind.capitalize()} {lib_id!r} not found."
    message += missing_library_hint(kind, lib_id, project_dir)
    similar = library.search_library(kind, lib_id.partition(":")[2], 5, project_dir)["results"]
    if similar:
        message += f" Similar: {', '.join(similar)}."
    return ValueError(message)


def _properties(node: SexpList) -> dict[str, str]:
    return {
        str(p.children[1]): str(p.children[2])
        for p in node.find_all("property") if len(p.children) >= 3
    }


def _numbers(node: SexpList | None) -> list[float]:
    """The numeric atoms of a list, e.g. (at 1 2 90) -> [1.0, 2.0, 90.0]."""
    if node is None:
        return []
    return [float(c) for c in node.children[1:] if isinstance(c, (int, float))]


def _is_hidden(node: SexpList) -> bool:
    """Whether a list carries a bare "hide" (KiCad 8 pins) or (hide yes)."""
    return "hide" in node.children or str(node.find_value("hide")) == "yes"


# ── Symbols ─────────────────────────────────────────────────────────────────

_SUB_SYMBOL_RE = re.compile(r"_(\d+)_(\d+)$")


def _pin_info(pin: SexpList, unit: int, body_style: int, include_alternates: bool) -> dict:
    x, y, rotation = (_numbers(pin.find("at")) + [0.0, 0.0, 0.0])[:3]
    name = str(pin.find_value("name") or "")
    info = {
        "number": str(pin.find_value("number") or ""),
        "name": "" if name == "~" else name,  # KiCad's spelling of "no name"
        "type": str(pin.children[1]) if len(pin.children) > 1 else "",
        "unit": unit,
        "x": x,
        "y": y,
        "rotation": rotation,
    }
    if body_style > 1:
        info["body_style"] = body_style
    if _is_hidden(pin):
        info["hidden"] = True
    alternates = [str(a.children[1]) for a in pin.find_all("alternate") if len(a.children) > 1]
    if alternates and include_alternates:
        info["alternates"] = alternates
    elif alternates:
        info["alternate_count"] = len(alternates)
    return info


def symbol_info(
    lib_id: str, project_dir: Path | None = None, include_alternates: bool = False
) -> dict:
    """Describe a library symbol: fields, units and pins.

    Raises ValueError if the symbol or its library cannot be used.
    """
    lib_name, name = _split_id(lib_id)
    symbol = library.load_symbol(lib_name, name, project_dir)
    lib = resolve_library("symbol", lib_name, project_dir)
    if symbol is None or lib is None:
        raise _not_found("symbol", lib_id, project_dir)

    pins: list[dict] = []
    units: set[int] = set()
    unit_names: dict[int, str] = {}
    for sub in symbol.find_all("symbol"):
        match = _SUB_SYMBOL_RE.search(str(sub.children[1]))
        if not match:
            continue
        unit, body_style = int(match.group(1)), int(match.group(2))
        if unit:
            units.add(unit)
            unit_name = sub.find_value("unit_name")
            if unit_name is not None:
                unit_names[unit] = str(unit_name)
        pins.extend(
            _pin_info(pin, unit, body_style, include_alternates) for pin in sub.find_all("pin")
        )

    props = _properties(symbol)
    standard = {
        "Reference", "Value", "Footprint", "Datasheet", "Description",
        "ki_description", "ki_keywords", "ki_fp_filters", "ki_locked",
    }
    return {
        "lib_id": lib_id,
        "library_path": str(lib.path),
        "library_source": lib.source,
        "reference_prefix": props.get("Reference", ""),
        "value": props.get("Value", ""),
        "description": props.get("Description") or props.get("ki_description", ""),
        "keywords": props.get("ki_keywords", ""),
        "datasheet": props.get("Datasheet", ""),
        "footprint": props.get("Footprint", ""),
        "footprint_filters": props.get("ki_fp_filters", "").split(),
        "is_power": symbol.find("power") is not None,
        "unit_count": max(units, default=1),
        "unit_names": unit_names,
        "pin_count": len({p["number"] for p in pins}),
        "pins": pins,
        "other_properties": {k: v for k, v in props.items() if k not in standard},
    }


# ── Footprints ──────────────────────────────────────────────────────────────


def _layer_bounds(footprint: SexpList, layer: str) -> dict | None:
    """Bounding box of the graphics (not text) on a layer, in mm."""
    points = [
        point for shape in footprint.children
        if isinstance(shape, SexpList) and str(shape.find_value("layer")) == layer
        for point in extent_points(shape)
    ]
    if not points:
        return None
    xs, ys = zip(*points)
    box = {"x_min": min(xs), "y_min": min(ys), "x_max": max(xs), "y_max": max(ys)}
    box["width"] = box["x_max"] - box["x_min"]
    box["height"] = box["y_max"] - box["y_min"]
    return {k: round(v, 4) + 0.0 for k, v in box.items()}


def _pad_info(pad: SexpList) -> dict:
    x, y, rotation = (_numbers(pad.find("at")) + [0.0, 0.0, 0.0])[:3]
    width, height = (_numbers(pad.find("size")) + [0.0, 0.0])[:2]
    layers = pad.find("layers")
    info = {
        "number": str(pad.children[1]),
        "type": str(pad.children[2]),
        "shape": str(pad.children[3]),
        "x": x,
        "y": y,
        "rotation": rotation,
        "width": width,
        "height": height,
        "layers": [str(c) for c in layers.children[1:]] if layers else [],
    }
    drill = pad.find("drill")
    if drill is not None:
        size = _numbers(drill)
        if size:
            info["drill"] = {
                "shape": "oval" if "oval" in drill.children else "circle",
                "width": size[0],
                "height": size[-1],
            }
        offset = _numbers(drill.find("offset"))
        if offset:
            info["shape_offset"] = {"x": offset[0], "y": offset[1]}
    ratio = _numbers(pad.find("roundrect_rratio"))
    if ratio:
        info["corner_ratio"] = ratio[0]
    return info


def _model_info(model: SexpList, project_dir: Path | None) -> dict:
    path = str(model.children[1])
    resolved = expand_path(path, project_dir)
    return {"path": path, "resolved_path": resolved, "exists": Path(resolved).is_file()}


def footprint_info(lib_id: str, project_dir: Path | None = None) -> dict:
    """Describe a library footprint: pads, extents, attributes and 3D models.

    Raises ValueError if the footprint or its library cannot be used.
    """
    lib_name, name = _split_id(lib_id)
    if project_dir is not None:
        project_dir = find_project_dir(project_dir)
    footprint = library.load_footprint(lib_name, name, project_dir)
    lib = resolve_library("footprint", lib_name, project_dir)
    if footprint is None or lib is None:
        raise _not_found("footprint", lib_id, project_dir)

    pads = [_pad_info(p) for p in footprint.find_all("pad") if len(p.children) >= 4]
    attr = footprint.find("attr")
    return {
        "lib_id": lib_id,
        "library_path": str(lib.path),
        "library_source": lib.source,
        "description": str(footprint.find_value("descr") or ""),
        "tags": str(footprint.find_value("tags") or ""),
        "attributes": [str(c) for c in attr.children[1:]] if attr else [],
        "pad_count": len({p["number"] for p in pads if p["number"]}),
        "pads": pads,
        "courtyard": _layer_bounds(footprint, "F.CrtYd"),
        "courtyard_back": _layer_bounds(footprint, "B.CrtYd"),
        "body": _layer_bounds(footprint, "F.Fab"),
        "models": [
            _model_info(m, project_dir) for m in footprint.find_all("model")
            if len(m.children) >= 2
        ],
    }


# ── Libraries ───────────────────────────────────────────────────────────────

_SOURCES = ("project", "global", "installed")


def _library_entry(lib: Library) -> dict:
    entry = {"name": lib.name, "source": lib.source, "path": str(lib.path)}
    if lib.type.lower() != "kicad":
        entry["type"] = lib.type
    for key in ("description", "problem", "warning"):
        value = getattr(lib, key)
        if value:
            entry[key] = value
    return entry


def list_libraries(
    kind: str = "all", source: str = "all", query: str = "", project_dir: Path | None = None
) -> dict:
    """List the libraries a project can refer to, with problems. See the server tool."""
    if kind != "all" and kind not in KINDS:
        raise ValueError(f"Unknown kind {kind!r}; use 'all', 'symbol' or 'footprint'.")
    if source != "all" and source not in _SOURCES:
        raise ValueError(f"Unknown source {source!r}; use 'all', {', '.join(map(repr, _SOURCES))}.")
    if project_dir is not None:
        project_dir = find_project_dir(project_dir)

    result: dict = {
        "project_dir": str(project_dir) if project_dir is not None else None,
        "global_table_dir": str(config_dir()),
        "table_problems": [],
    }
    terms = query.lower().split()
    for each in KINDS if kind == "all" else (kind,):
        libraries, table_problems = list_all(each, project_dir)
        result["table_problems"] += table_problems
        result[f"installed_{each}_dir"] = str(installed_dir(each))
        result[f"{each}_libraries"] = [
            _library_entry(lib) for lib in libraries
            if source in ("all", lib.source)
            and all(t in f"{lib.name} {lib.description}".lower() for t in terms)
        ]
    return result
