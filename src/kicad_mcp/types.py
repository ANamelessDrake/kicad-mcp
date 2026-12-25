"""Shared data types for KiCad MCP server."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Point:
    x: float
    y: float


@dataclass
class PinInfo:
    number: str
    uuid: str


@dataclass
class SymbolInstance:
    """A placed symbol in a schematic."""
    uuid: str
    lib_id: str
    reference: str
    value: str
    footprint: str
    position: Point
    rotation: float
    pins: list[PinInfo] = field(default_factory=list)
    unit: int = 1
    mirror: str | None = None  # None, "x" or "y"
    dnp: bool = False
    in_bom: bool = True
    on_board: bool = True
    exclude_from_sim: bool = False
    # Sheet name to reference, only for a file that a design uses more than once
    references: dict[str, str] | None = None


@dataclass
class WireInfo:
    """A wire segment in a schematic."""
    uuid: str
    points: list[Point]


@dataclass
class LabelInfo:
    """A net label in a schematic."""
    uuid: str
    name: str
    position: Point
    rotation: float
    label_type: str = "label"  # "label", "global_label", "hierarchical_label"
    shape: str | None = None  # "input", "output", ...; None for local labels


@dataclass
class MarkInfo:
    """A junction dot or a no-connect flag."""
    uuid: str
    position: Point


@dataclass
class BusEntryInfo:
    """The diagonal stub between a wire and a bus."""
    uuid: str
    position: Point
    end: Point


@dataclass
class TextInfo:
    """A text, or a text box, which also has a size."""
    uuid: str
    text: str
    position: Point
    rotation: float
    size: Point | None = None


@dataclass
class SheetPinInfo:
    uuid: str
    name: str
    shape: str
    position: Point


@dataclass
class SheetInfo:
    """A sheet symbol, which stands for another schematic file."""
    uuid: str
    name: str
    file: str
    position: Point  # top left corner
    size: Point
    pins: list[SheetPinInfo] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)  # one per use


@dataclass
class PadInfo:
    """A pad on a PCB footprint."""
    number: str
    net_number: int
    net_name: str
    position: Point  # relative to the footprint origin, unrotated
    absolute_position: Point | None = None  # board coordinates


@dataclass
class FootprintInstance:
    """A placed footprint on a PCB."""
    uuid: str
    footprint_lib: str
    reference: str
    value: str
    position: Point
    rotation: float
    layer: str
    pads: list[PadInfo] = field(default_factory=list)


@dataclass
class TraceInfo:
    """A copper trace segment on a PCB."""
    uuid: str
    start: Point
    end: Point
    width: float
    layer: str
    net: int


@dataclass
class ViaInfo:
    """A via on a PCB."""
    uuid: str
    position: Point
    size: float
    drill: float
    net: int


@dataclass
class ZoneInfo:
    """A copper zone/pour on a PCB."""
    uuid: str
    net_number: int
    net_name: str
    layer: str
    outline: list[Point]


@dataclass
class NetInfo:
    """A net declaration in a PCB."""
    number: int
    name: str


@dataclass
class SchematicData:
    """Parsed schematic data."""
    symbols: list[SymbolInstance] = field(default_factory=list)
    wires: list[WireInfo] = field(default_factory=list)
    labels: list[LabelInfo] = field(default_factory=list)
    junctions: list[MarkInfo] = field(default_factory=list)
    no_connects: list[MarkInfo] = field(default_factory=list)
    buses: list[WireInfo] = field(default_factory=list)
    bus_entries: list[BusEntryInfo] = field(default_factory=list)
    sheets: list[SheetInfo] = field(default_factory=list)
    texts: list[TextInfo] = field(default_factory=list)
    paper: str = ""
    title_block: dict[str, str] = field(default_factory=dict)


@dataclass
class PCBData:
    """Parsed PCB data."""
    nets: list[NetInfo] = field(default_factory=list)
    footprints: list[FootprintInstance] = field(default_factory=list)
    traces: list[TraceInfo] = field(default_factory=list)
    vias: list[ViaInfo] = field(default_factory=list)
    zones: list[ZoneInfo] = field(default_factory=list)
    board_outline: list[Point] = field(default_factory=list)
