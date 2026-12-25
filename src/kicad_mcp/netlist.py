"""Read KiCad's XML netlist: components with their fields, and nets with their pins."""

from __future__ import annotations

import fnmatch
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


@dataclass
class Component:
    """A schematic component (all units of a multi-unit part together)."""
    ref: str
    value: str
    footprint: str
    fields: dict[str, str] = field(default_factory=dict)
    dnp: bool = False
    in_bom: bool = True


@dataclass
class Pin:
    ref: str
    pin: str
    function: str  # pin name in the symbol, "" if it has none
    type: str = ""  # electrical type, with "+no_connect" if the pin has that flag


@dataclass
class Netlist:
    components: list[Component] = field(default_factory=list)
    nets: dict[str, list[Pin]] = field(default_factory=dict)


def natural_key(text: str) -> list[tuple[int, int | str]]:
    """Sort key that puts R2 before R10."""
    return [(0, int(p)) if p.isdecimal() else (1, p) for p in re.split(r"(\d+)", text) if p]


def parse_xml(path: str) -> Netlist:
    """Parse a netlist written by `kicad-cli sch export netlist --format kicadxml`."""
    root = ET.parse(path).getroot()
    result = Netlist()
    for comp in root.iterfind("components/comp"):
        flags = {p.get("name") for p in comp.iterfind("property")}
        result.components.append(Component(
            ref=comp.get("ref", ""),
            value=comp.findtext("value") or "",
            footprint=comp.findtext("footprint") or "",
            fields={f.get("name", ""): f.text or "" for f in comp.iterfind("fields/field")},
            dnp="dnp" in flags,
            in_bom="exclude_from_bom" not in flags,
        ))
    for net in root.iterfind("nets/net"):
        result.nets[net.get("name", "")] = [
            Pin(node.get("ref", ""), node.get("pin", ""), node.get("pinfunction", ""),
                node.get("pintype", ""))
            for node in net.iterfind("node")
        ]
    return result


def _net_matches(name: str, wanted: str) -> bool:
    """Whether a net is meant by `wanted`: full name, last path part, or * ? pattern."""
    pattern = wanted.lower().replace("[", "[[]")  # bus members like D[0] are literal
    candidates = [name.lower()]
    if "/" not in wanted:
        candidates.append(name.lower().rsplit("/", 1)[-1])
    return any(fnmatch.fnmatchcase(c, pattern) for c in candidates)


def compact(data: Netlist, net: str | None = None, ref: str | None = None) -> dict:
    """Nets as {name: [{ref, pin, function}]}, optionally only some of them.

    net: net name; "SDA" also finds "/SDA" and "/sheet/SDA"; * and ? are wildcards.
    ref: only nets that connect to this component.

    Pins KiCad reports as unconnected are listed apart. Raises ValueError if
    the net or component does not exist.
    """
    if ref is not None and all(c.ref.lower() != ref.lower() for c in data.components):
        raise ValueError(f"No component {ref!r} in the netlist.")
    if net is not None and not any(_net_matches(name, net) for name in data.nets):
        raise ValueError(f"No net matches {net!r}.")

    nets: dict[str, list[dict]] = {}
    unconnected: list[dict] = []
    for name in sorted(data.nets, key=natural_key):
        pins = data.nets[name]
        if net is not None and not _net_matches(name, net):
            continue
        if ref is not None and all(p.ref.lower() != ref.lower() for p in pins):
            continue
        entries = [
            {"ref": p.ref, "pin": p.pin, **({"function": p.function} if p.function else {})}
            for p in sorted(pins, key=lambda p: (natural_key(p.ref), natural_key(p.pin)))
        ]
        if name.startswith("unconnected-("):
            unconnected += entries
        else:
            nets[name] = entries
    return {"nets": nets, "net_count": len(nets), "unconnected_pins": unconnected}
