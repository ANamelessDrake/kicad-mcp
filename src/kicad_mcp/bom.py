"""Bill of materials: read from a schematic or CSV, group, and write CSV files."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .netlist import Component, natural_key

FAB_FORMATS = ("jlcpcb", "pcbway")

# Field and column names, compared without case, spaces or punctuation:
# "LCSC", "LCSC Part Number", "JLCPCB Part #", "lcsc_part_no", ...
_LCSC_NAME = re.compile(r"(lcsc|jlc|jlcpcb)(part)?(number|num|no|nr|pn|id|code|sku)?s?")
_LCSC_VALUE = re.compile(r"C\d+", re.IGNORECASE)
_MPN_NAME = re.compile(
    r"mpn|partnumber|partno|"
    r"(manufacturer|manufacturers|mfr|mfg|mf)(part)?(number|num|no|nr|pn)|"
    r"(manufacturer|manufacturers|mfr|mfg)part")
_MANUFACTURER_NAME = re.compile(r"manufacturer|manufacturers|manufacturername|mfr|mfg|mf")
_REFS_NAME = re.compile(r"refs?|references?|designators?|refdes|referencedesignators?")
_VALUE_NAME = re.compile(r"value|val|comment")
_FOOTPRINT_NAME = re.compile(r"footprint|package")
_DNP_NAME = re.compile(r"dnp|donotpopulate")


@dataclass
class Part:
    """One BOM line: designators that are the same part."""
    refs: list[str]
    value: str = ""
    footprint: str = ""
    lcsc: str = ""
    mpn: str = ""
    manufacturer: str = ""
    dnp: bool = False
    in_bom: bool = True

    @property
    def fitted(self) -> bool:
        return self.in_bom and not self.dnp


def _pick(fields: dict[str, str], name: re.Pattern, value: re.Pattern | None = None) -> str:
    """First non-empty field whose normalized name (and value, if given) matches."""
    for key, text in fields.items():
        text = (text or "").strip()
        if text and name.fullmatch(re.sub(r"[^a-z0-9]", "", (key or "").lower())):
            if value is None or value.fullmatch(text):
                return text
    return ""


def _lcsc_number(fields: dict[str, str]) -> str:
    return _pick(fields, _LCSC_NAME, _LCSC_VALUE).upper()


def from_components(components: list[Component]) -> list[Part]:
    """One ungrouped Part per schematic component, in designator order."""
    return [
        Part(
            refs=[c.ref], value=c.value, footprint=c.footprint, lcsc=_lcsc_number(c.fields),
            mpn=_pick(c.fields, _MPN_NAME), manufacturer=_pick(c.fields, _MANUFACTURER_NAME),
            dnp=c.dnp, in_bom=c.in_bom,
        )
        for c in sorted(components, key=lambda c: natural_key(c.ref))
    ]


def group(parts: list[Part]) -> list[Part]:
    """Merge parts that are the same thing to buy into one line each."""
    lines: dict[tuple, Part] = {}
    for part in parts:
        key = (part.value, part.footprint, part.lcsc, part.mpn, part.manufacturer,
               part.dnp, part.in_bom)
        if key in lines:
            lines[key].refs.extend(part.refs)
        else:
            lines[key] = replace(part, refs=list(part.refs))
    for line in lines.values():
        line.refs.sort(key=natural_key)
    return list(lines.values())


def split_refs(text: str) -> list[str]:
    """Split "R1, R2 C3" and expand KiCad's ranges ("R1-R4")."""
    refs: list[str] = []
    for item in re.split(r"[,;\s]+", text.strip()):
        span = re.fullmatch(r"([A-Za-z_]+)(\d+)-\1(\d+)", item)
        if span:
            refs += [f"{span[1]}{n}" for n in range(int(span[2]), int(span[3]) + 1)]
        elif item:
            refs.append(item)
    return refs


def read_csv(path: str) -> list[Part]:
    """Read a BOM CSV: one line per part or per group, "," or ";" separated.

    Raises ValueError if it has no designator column.
    """
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")  # Excel's "CSV" on Windows
    lines = text.splitlines(keepends=True)
    header = lines[0] if lines else ""
    delimiter = max(",;\t", key=header.count)
    reader = csv.DictReader(lines, delimiter=delimiter)
    names = [re.sub(r"[^a-z0-9]", "", (n or "").lower()) for n in reader.fieldnames or []]
    if not any(_REFS_NAME.fullmatch(n) for n in names):
        raise ValueError(
            f"{path} has no designator column (Reference, Refs or Designator); "
            f"found: {', '.join(reader.fieldnames or []) or 'nothing'}")

    parts = []
    for row in reader:
        row.pop(None, None)  # cells beyond the header
        refs = split_refs(_pick(row, _REFS_NAME))
        if not refs:
            continue
        parts.append(Part(
            refs=refs, value=_pick(row, _VALUE_NAME), footprint=_pick(row, _FOOTPRINT_NAME),
            lcsc=_lcsc_number(row), mpn=_pick(row, _MPN_NAME),
            manufacturer=_pick(row, _MANUFACTURER_NAME),
            dnp=_pick(row, _DNP_NAME).lower() not in ("", "0", "no", "false"),
        ))
    return parts


def _write(path: str, header: list[str], rows: list[list]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def write_fab_bom(
    parts: list[Part], output_path: str, fmt: str, placed: set[str] | None = None,
) -> dict:
    """Write a BOM in a fab's column layout and report what it leaves out.

    placed: designators in the CPL; other parts are dropped from the BOM.

    Returns bom_lines, bom_dropped (fitted parts that are not in the CPL),
    bom_missing_lcsc (lines without the part number this fab uses) and
    placed_without_bom (CPL parts no BOM line covers).
    """
    if fmt not in FAB_FORMATS:
        raise ValueError(f"Unknown BOM format {fmt!r}; use one of: {', '.join(FAB_FORMATS)}.")
    dropped: list[str] = []
    kept: list[Part] = []
    for part in parts:
        if not part.fitted:
            continue
        refs = [r for r in part.refs if placed is None or r in placed]
        dropped += [r for r in part.refs if r not in refs]
        if refs:
            kept.append(replace(part, refs=refs))

    lines = group(kept)
    rows, missing = [], []
    for line in lines:
        number = line.lcsc if fmt == "jlcpcb" else line.mpn or line.lcsc
        designators = ",".join(line.refs)
        if not number:
            missing.append(designators)
        rows.append([line.value, designators, line.footprint, number])
    number_column = "LCSC Part Number" if fmt == "jlcpcb" else "Manufacturer Part"
    _write(output_path, ["Comment", "Designator", "Footprint", number_column], rows)

    covered = {r for line in lines for r in line.refs}
    return {
        "bom_lines": len(lines),
        "bom_dropped": sorted(set(dropped), key=natural_key),
        "bom_missing_lcsc": missing,
        "placed_without_bom": sorted((placed or set()) - covered, key=natural_key),
    }


def write_generic_bom(parts: list[Part], output_path: str, include_dnp: bool = False) -> dict:
    """Write a BOM with all known columns. It can be read back with read_csv."""
    lines = group([p for p in parts if p.in_bom and (include_dnp or not p.dnp)])
    _write(
        output_path,
        ["Reference", "Quantity", "Value", "Footprint", "LCSC Part Number",
         "Manufacturer", "Manufacturer Part Number", "DNP"],
        [[",".join(p.refs), len(p.refs), p.value, p.footprint, p.lcsc, p.manufacturer,
          p.mpn, "DNP" if p.dnp else ""] for p in lines],
    )
    return {
        "bom_lines": len(lines),
        "bom_missing_lcsc": [",".join(p.refs) for p in lines if not p.lcsc],
    }
