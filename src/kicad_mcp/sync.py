"""Update a board from its schematic, like KiCad's "Update PCB from Schematic".

Footprints are matched to symbols by the symbol's UUID path, which survives
renumbering, and only then by reference. A match is updated in place, so its
position, side, rotation and UUID stay.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import cli, geometry, guard, layout, libtables, netlist, pcb, schematic
from .board_items import at_angle, flag, item_uuid, reference, xy
from .guard import BOARD
from .sexp_parser import QuotedString, SexpList, parse, write_file

logger = logging.getLogger("kicad_mcp")

# Order in which KiCad 8 writes a footprint's header; graphics and pads follow.
_FOOTPRINT_ORDER = {tag: i for i, tag in enumerate((
    "locked", "layer", "uuid", "at", "descr", "tags", "property", "path", "sheetname",
    "sheetfile", "solder_mask_margin", "solder_paste_margin", "solder_paste_ratio",
    "clearance", "zone_connect", "attr",
))}
_ATTRIBUTES = ("smd", "through_hole", "board_only", "exclude_from_pos_files", "exclude_from_bom",
               "allow_missing_courtyard", "dnp", "allow_soldermask_bridges")
_FILTERS = "ki_fp_filters"
# Properties of a footprint that are not symbol fields
_OWN_PROPERTIES = frozenset({"Reference", "Value", "Footprint", _FILTERS})


def sync_from_schematic(
    schematic_path: str, pcb_path: str, delete_extra: bool = False, dry_run: bool = False,
) -> dict:
    """Update a PCB from its schematic.

    Matched footprints get the symbol's reference, value, fields, DNP and BOM
    attributes, pad nets and sheet links, and are replaced in place when the
    symbol asks for another library footprint. Missing ones are added beside
    the board. Tracks, vias and zones follow a net whose pads all moved to
    one other net. Unused net declarations are dropped.

    Args:
        schematic_path: The root schematic.
        pcb_path: The board, created if missing.
        delete_extra: Also delete footprints that no symbol asks for, except
            locked and board-only ones. They are only reported otherwise.
        dry_run: Report what would change without writing.

    If kicad-cli can't export the netlist, missing footprints of the root
    sheet are still added, but nothing else is changed; "netlist_source" and
    "warnings" in the result say so.
    """
    guard.check_path(schematic_path, guard.SCHEMATIC)
    guard.check_path(pcb_path, BOARD, create=True)
    with guard.file_lock(schematic_path, pcb_path, operation="sync_from_schematic"):
        return _Sync(schematic_path, pcb_path).run(delete_extra, dry_run)


@dataclass
class _Match:
    component: netlist.Component
    footprint: SexpList
    changes: dict = field(default_factory=dict)


class _Sync:
    def __init__(self, schematic_path: str, pcb_path: str) -> None:
        self.warnings: list[str] = []
        self.skipped: list[dict] = []
        self.pcb_path = pcb_path
        self.from_netlist = True
        try:
            self.netlist = cli.load_netlist(schematic_path)
        except (RuntimeError, OSError, SyntaxError) as e:  # ET.ParseError is a SyntaxError
            logger.warning("sync: netlist export failed, falling back to schematic parse: %s", e)
            self.from_netlist = False
            self.netlist = _netlist_from_root_sheet(schematic_path)
            self.warnings.append(
                f"kicad-cli netlist export failed ({e}); pad nets were not updated and "
                "existing footprints were left alone. Only parts on the root sheet were considered."
            )
        self.netlist.nets.pop("", None)
        for comp in self.netlist.components:
            comp.sheet_file = _relative_sheet_file(comp.sheet_file, Path(schematic_path))
        self.power_nets = netlist.power_nets(schematic_path)
        self.exists = Path(pcb_path).exists()
        self.root = pcb._load_or_create(pcb_path)
        self.pins = {(p.ref, p.pin): (name, p) for name, pins in self.netlist.nets.items()
                     for p in pins}

    # ── Steps ───────────────────────────────────────────────────────────────

    def run(self, delete_extra: bool, dry_run: bool) -> dict:
        nets_before = {str(n.children[2]) for n in self.root.find_all("net")
                       if len(n.children) > 2}
        wanted = [c for c in self.netlist.components if c.on_board and not c.ref.startswith("#")]
        matches, missing, extra = self._match(wanted)

        moved_nets: dict[str, Counter[str]] = {}
        updated_pads = cleared_pads = 0
        deleted: list[str] = []
        if self.from_netlist:
            if delete_extra:
                deleted, extra = self._delete(extra)
            matched = {id(m.footprint) for m in matches}
            for fp in self.root.find_all("footprint"):
                if id(fp) not in matched:  # its pads keep their nets
                    for pad in fp.find_all("pad"):
                        moved_nets.setdefault(_pad_net(pad), Counter())[_pad_net(pad)] += 1
            for match in matches:
                self._update(match, moved_nets)
        added = self._add_missing(missing)
        if self.from_netlist:
            for match in matches + added:
                set_count, clear_count = self._connect_pads(match)
                updated_pads += set_count
                cleared_pads += clear_count

        followed = self._move_copper(moved_nets) if self.from_netlist else []
        for name in sorted(self.netlist.nets.keys() | self.power_nets):
            pcb._ensure_net(self.root, name)
        if self.from_netlist:
            self._drop_unused_nets()
        nets_after = {str(n.children[2]) for n in self.root.find_all("net")}

        changed = [m for m in matches if m.changes]
        changes_made = bool(changed or added or deleted or updated_pads or cleared_pads or followed
                            or nets_before != nets_after or not self.exists)
        if changes_made and not dry_run:
            write_file(self.pcb_path, self.root)

        result = {
            "added_nets": sorted(nets_after - nets_before - {""}),
            "removed_nets": sorted(nets_before - nets_after),
            "added_footprints": [m.component.ref for m in added],
            "updated_footprints": [{"ref": m.component.ref, **m.changes} for m in changed],
            "deleted_footprints": deleted,
            "not_in_schematic": [_describe(fp) for fp in extra] if self.from_netlist else [],
            "skipped_footprints": self.skipped,
            "updated_pads": updated_pads,
            "cleared_pads": cleared_pads,
            "renamed_copper": followed,
            "stale_copper": self._stale_copper() if self.from_netlist else [],
            "total_components": len(self.netlist.components),
            "total_pin_net_mappings": len(self.pins) if self.from_netlist else 0,
            "netlist_source": "kicad-cli" if self.from_netlist else "schematic",
            "changed": changes_made,
            "dry_run": dry_run,
        }
        if self.warnings:
            result["warnings"] = self.warnings
        return result

    def _match(
        self, components: list[netlist.Component],
    ) -> tuple[list[_Match], list[netlist.Component], list[SexpList]]:
        """Pair components with footprints. Returns (matches, missing, extra footprints)."""
        free = [fp for fp in self.root.find_all("footprint")
                if "board_only" not in _attributes(fp)]
        by_path: dict[str, list[SexpList]] = {}
        for fp in free:
            by_path.setdefault(str(fp.find_value("path") or ""), []).append(fp)

        matches: list[_Match] = []
        unmatched: list[netlist.Component] = []
        used: set[int] = set()
        for comp in components:
            candidates = [
                fp for uuid in comp.uuids for fp in by_path.get(comp.sheet_path + uuid, [])
                if id(fp) not in used
            ]
            # A footprint copied on the board shares its path with the original
            candidates.sort(key=lambda fp: reference(fp) != comp.ref)
            if candidates:
                used.add(id(candidates[0]))
                matches.append(_Match(comp, candidates[0]))
            else:
                unmatched.append(comp)

        missing: list[netlist.Component] = []
        by_ref: dict[str, SexpList] = {}
        for fp in free:
            if id(fp) not in used:
                by_ref.setdefault(reference(fp), fp)
        for comp in unmatched:
            fp = by_ref.pop(comp.ref, None)
            if fp is None:
                missing.append(comp)
            else:
                used.add(id(fp))
                matches.append(_Match(comp, fp))
        return matches, missing, [fp for fp in free if id(fp) not in used]

    def _update(self, match: _Match, moved_nets: dict[str, Counter[str]]) -> None:
        """Bring one existing footprint in line with its symbol, except for pad nets."""
        comp, fp = match.component, match.footprint
        for pad in fp.find_all("pad"):
            old = _pad_net(pad)
            if old:
                new = self.pins.get((comp.ref, str(pad.children[1])), ("", None))[0]
                moved_nets.setdefault(old, Counter())[new] += 1

        if not comp.footprint:
            self.skipped.append({"ref": comp.ref, "reason": "no footprint assigned, kept the existing one"})
        elif comp.footprint != str(fp.children[1]):
            try:
                fp = self._replace(comp, fp)
            except ValueError as e:
                self.skipped.append(
                    {"ref": comp.ref, "reason": f"kept {match.footprint.children[1]}: {e}"})
            else:
                match.changes["footprint"] = [str(match.footprint.children[1]), comp.footprint]
                # Start from the old texts, so that changes to them are reported too
                for name in ("Reference", "Value", *comp.fields):
                    text = _property_text(match.footprint, name)
                    if text is not None and name not in ("Footprint", _FILTERS):
                        _set_property(fp, name, text)
                match.footprint = fp
        match.changes.update(_apply_component(fp, comp))

    def _replace(self, comp: netlist.Component, old: SexpList) -> SexpList:
        """Put comp's library footprint in place of old and return it."""
        x, y = xy(old.find("at")) or (0.0, 0.0)
        new = self._new_footprint(comp, x, y, at_angle(old.find("at")),
                                  str(old.find_value("layer")))
        if old.find("uuid") and new.find("uuid"):
            new.find("uuid").children[1] = QuotedString(item_uuid(old))
        if flag(old, "locked"):
            new.children.insert(2, SexpList(["locked", "yes"]))
        # The user sets this one on the board, the schematic doesn't know it
        _set_flag(new, "exclude_from_pos_files", "exclude_from_pos_files" in _attributes(old))
        own = {str(p.children[1]) for p in new.find_all("property")}
        for prop in old.find_all("property"):
            if len(prop.children) > 2 and str(prop.children[1]) not in own:
                _insert_ordered(new, prop)
        for tag in ("path", "sheetname", "sheetfile"):
            node = old.find(tag)
            if node:
                _insert_ordered(new, node)
        index = next(i for i, child in enumerate(self.root.children) if child is old)
        self.root.children[index] = new
        return new

    def _new_footprint(
        self, comp: netlist.Component, x: float, y: float, rotation: float = 0, layer: str = "F.Cu",
    ) -> SexpList:
        scratch = SexpList(["kicad_pcb"])
        pcb._place_footprint_in_root(scratch, comp.footprint, comp.ref, comp.value, x, y, rotation,
                                     layer, project_dir=Path(self.pcb_path).parent)
        return scratch.children[-1]

    def _add_missing(self, components: list[netlist.Component]) -> list[_Match]:
        """Add footprints beside the board, packed by size and grouped by sheet."""
        groups: dict[str, list[_Match]] = {}
        for comp in components:
            if comp.ref.endswith("?"):
                reason = "not annotated: the symbol has no number yet"
            elif not comp.footprint:
                reason = "no footprint assigned"
            else:
                try:
                    fp = self._new_footprint(comp, 0, 0)
                except ValueError as e:
                    reason = str(e)
                else:
                    groups.setdefault(comp.sheet_path, []).append(_Match(comp, fp))
                    continue
            self.skipped.append({"ref": comp.ref, "reason": reason})
        if not groups:
            return []

        in_use = [layout.placed_box(fp) for fp in self.root.find_all("footprint")]
        outline = layout.bounds(p for loop in geometry.edge_loops(self.root) for p in loop)
        if outline:
            in_use.append(outline)
        occupied = layout.bounds(p for b in in_use for p in ((b.x0, b.y0), (b.x1, b.y1)))
        for group in groups.values():
            group.sort(key=lambda m: netlist.natural_key(m.component.ref))
        origins, fits = layout.place_beside(
            [[layout.footprint_box(m.footprint) for m in group] for group in groups.values()],
            occupied, layout.page_size(self.root))
        if not fits:
            self.warnings.append("The new footprints don't fit on the drawing sheet beside the "
                                 "board, so some are outside it. Move them or choose larger paper.")
        added = []
        for group, spots in zip(groups.values(), origins):
            for match, (x, y) in zip(group, spots):
                pcb._set_at(match.footprint.find("at"), x, y, 0, keep_zero=False)
                _apply_component(match.footprint, match.component)
                self.root.children.append(match.footprint)
                added.append(match)
        return added

    def _delete(self, extra: list[SexpList]) -> tuple[list[str], list[SexpList]]:
        """Delete footprints that aren't locked. Returns (references, footprints kept)."""
        deleted, kept, uuids = [], [], set()
        for fp in extra:
            if flag(fp, "locked"):
                kept.append(fp)
                continue
            self.root.remove_child(fp)
            deleted.append(reference(fp))
            uuids.add(item_uuid(fp))
        drop_members(self.root, uuids)
        return deleted, kept

    # ── Nets ────────────────────────────────────────────────────────────────

    def _connect_pads(self, match: _Match) -> tuple[int, int]:
        """Give each pad its pin's net and pin data. Returns (pads set, pads cleared)."""
        updated = cleared = 0
        numbers = set()
        for pad in match.footprint.find_all("pad"):
            if len(pad.children) < 2:
                continue
            number = str(pad.children[1])
            numbers.add(number)
            on_copper = any(str(name).endswith(".Cu") for name in
                            (pad.find("layers") or SexpList()).children[1:])
            net, pin = self.pins.get((match.component.ref, number), ("", None))
            old = _pad_net(pad)
            if pin is None or not on_copper:
                net = ""
            if net:
                node = SexpList(["net", pcb._ensure_net(self.root, net), QuotedString(net)])
            else:
                node = None
            changed = _set_pad_node(pad, "net", node)
            has_data = pin is not None and on_copper
            changed |= _set_pad_node(pad, "pinfunction", SexpList(
                ["pinfunction", QuotedString(pin.function)]) if has_data and pin.function else None)
            changed |= _set_pad_node(pad, "pintype", SexpList(
                ["pintype", QuotedString(pin.type)]) if has_data and pin.type else None)
            if old and not net:
                cleared += 1
            elif changed:
                updated += 1
        unknown = sorted(
            {pin for ref, pin in self.pins if ref == match.component.ref} - numbers,
            key=netlist.natural_key)
        if unknown:
            self.warnings.append(
                f"{match.component.ref}: {match.footprint.children[1]} has no pad for "
                f"symbol pin(s) {', '.join(unknown)}.")
        return updated, cleared

    def _move_copper(self, moved_nets: dict[str, Counter[str]]) -> list[dict]:
        """Let tracks, vias and zones follow a net that all of its pads left for another."""
        targets = {}
        for old, votes in moved_nets.items():
            new = next(iter(votes))
            if len(votes) == 1 and old and new not in ("", old):
                targets[old] = new
        by_number = {int(n.children[1]): str(n.children[2]) for n in self.root.find_all("net")
                     if len(n.children) > 2}
        moved: Counter[str] = Counter()
        for item in _copper_items(self.root):
            old = _item_net(item, by_number)
            if old in targets:
                new = targets[old]
                item.find("net").children[1] = pcb._ensure_net(self.root, new)
                name = item.find("net_name")
                if name:
                    name.children[1] = QuotedString(new)
                moved[old] += 1
        return [{"from": old, "to": targets[old], "items": n} for old, n in sorted(moved.items())]

    def _drop_unused_nets(self) -> None:
        used = set()
        for node in _walk(self.root):
            net = node.find("net")
            if node is not self.root and net and len(net.children) > 1:
                used.add(int(net.children[1]))
        keep = self.netlist.nets.keys() | self.power_nets | {""}
        self.root.children = [
            c for c in self.root.children
            if not (isinstance(c, SexpList) and c.tag == "net" and len(c.children) > 2
                    and int(c.children[1]) not in used and str(c.children[2]) not in keep)
        ]

    def _stale_copper(self) -> list[dict]:
        """Tracks, vias and zones on nets that no pad has any more."""
        alive = {_pad_net(pad) for fp in self.root.find_all("footprint") for pad in fp.find_all("pad")}
        alive |= self.netlist.nets.keys() | self.power_nets | {""}
        by_number = {int(n.children[1]): str(n.children[2]) for n in self.root.find_all("net")
                     if len(n.children) > 2}
        counts: dict[str, Counter[str]] = {}
        for item in _copper_items(self.root):
            net = _item_net(item, by_number)
            if net not in alive:
                kind = {"segment": "tracks", "arc": "tracks", "via": "vias", "zone": "zones"}
                counts.setdefault(net, Counter())[kind.get(item.tag, "shapes")] += 1
        return [{"net": net, **c} for net, c in sorted(counts.items())]


# ── Fallback without a netlist ──────────────────────────────────────────────


def _netlist_from_root_sheet(schematic_path: str) -> netlist.Netlist:
    """Components on the root sheet only, without nets, units or attributes."""
    result = netlist.Netlist()
    seen: set[str] = set()
    for sym in schematic.read_schematic(schematic_path).symbols:
        if sym.reference and "?" not in sym.reference and sym.reference not in seen:
            seen.add(sym.reference)
            result.components.append(netlist.Component(
                sym.reference, sym.value, sym.footprint, uuids=[sym.uuid]))
    return result


def _relative_sheet_file(sheet_file: str, schematic: Path) -> str:
    """A sheet's file name relative to the project.

    Without a .kicad_pro, kicad-cli gives it relative to the working directory.
    """
    absolute = Path(os.path.abspath(sheet_file))
    if schematic.with_suffix(".kicad_pro").exists() or not sheet_file or not absolute.exists():
        return sheet_file
    return Path(os.path.relpath(absolute, os.path.abspath(schematic.parent))).as_posix()


# ── Board items ─────────────────────────────────────────────────────────────


def _walk(node: SexpList) -> Iterator[SexpList]:
    todo = [node]
    while todo:
        current = todo.pop()
        yield current
        todo += [c for c in current.children if isinstance(c, SexpList)]


def _copper_items(root: SexpList) -> list[SexpList]:
    """Everything on the board itself, not in a footprint, that has a net."""
    return [c for c in root.children if isinstance(c, SexpList)
            and c.tag not in ("net", "footprint") and c.find("net")]


def drop_members(root: SexpList, uuids: set[str]) -> None:
    """Take deleted items out of the groups and tuning patterns they were in."""
    for holder in root.find_all("group") + root.find_all("generated"):
        members = holder.find("members")
        if not members or not any(str(m) in uuids for m in members.children[1:]):
            continue
        members.children = [m for m in members.children if str(m) not in uuids]
        if len(members.children) == 1:
            root.remove_child(holder)


def _item_net(item: SexpList, by_number: dict[int, str]) -> str:
    return by_number.get(int(item.find("net").children[1]), "")


def _pad_net(pad: SexpList) -> str:
    net = pad.find("net")
    return str(net.children[2]) if net and len(net.children) > 2 else ""


def _set_pad_node(pad: SexpList, tag: str, node: SexpList | None) -> bool:
    """Replace, add or remove a pad's net, pinfunction or pintype. Returns whether it changed."""
    old = pad.find(tag)
    if old is None and node is None or old and node and old.children == node.children:
        return False
    if old:
        index = next(i for i, c in enumerate(pad.children) if c is old)
        pad.children[index:index + 1] = [node] if node else []
        return True
    order = ("net", "pinfunction", "pintype")
    before = order[:order.index(tag)]
    index = next((i + 1 for i in reversed(range(len(pad.children)))
                  if isinstance(pad.children[i], SexpList) and pad.children[i].tag in before), None)
    if index is None:  # KiCad writes the net just before these
        later = (*order, "die_length", "solder_mask_margin", "solder_paste_margin",
                 "solder_paste_margin_ratio", "clearance", "zone_connect", "thermal_bridge_width",
                 "thermal_bridge_angle", "thermal_gap", "options", "primitives", "teardrops",
                 "tenting", "uuid")
        index = next((i for i, c in enumerate(pad.children)
                      if isinstance(c, SexpList) and c.tag in later), len(pad.children))
    pad.children.insert(index, node)
    return True


def _describe(fp: SexpList) -> dict:
    return {"ref": reference(fp), "footprint": str(fp.children[1]),
            "uuid": item_uuid(fp)}


# ── Footprint header ────────────────────────────────────────────────────────


def _insert_ordered(fp: SexpList, node: SexpList) -> None:
    """Insert a header node where KiCad writes it."""
    rank = _FOOTPRINT_ORDER[node.tag]
    index = 2
    for i, child in enumerate(fp.children):
        if isinstance(child, SexpList) and _FOOTPRINT_ORDER.get(child.tag, 99) <= rank:
            index = i + 1
    fp.children.insert(index, node)


def _attributes(fp: SexpList) -> set[str]:
    attr = fp.find("attr")
    return {str(a) for a in attr.children[1:]} if attr else set()


def _set_flag(fp: SexpList, flag: str, on: bool) -> bool:
    """Set or clear one footprint attribute. Returns whether it changed."""
    flags = _attributes(fp)
    if (flag in flags) == on:
        return False
    flags ^= {flag}
    attr = fp.find("attr")
    if not flags:
        fp.remove_child(attr)
        return True
    if attr is None:
        attr = SexpList(["attr"])
        _insert_ordered(fp, attr)
    attr.children = ["attr", *sorted(flags, key=lambda f: _ATTRIBUTES.index(f)
                                     if f in _ATTRIBUTES else len(_ATTRIBUTES))]
    return True


def _set_link(fp: SexpList, tag: str, value: str) -> bool:
    """Set path, sheetname or sheetfile, or remove it if value is empty."""
    node = fp.find(tag)
    if (str(node.children[1]) if node else "") == value:
        return False
    if not value:
        fp.remove_child(node)
    elif node:
        node.children[1] = QuotedString(value)
    else:
        _insert_ordered(fp, SexpList([tag, QuotedString(value)]))
    return True


def _sheet_name(fp: SexpList, comp: netlist.Component) -> str:
    """The sheet name KiCad's own update gives a footprint.

    For the root sheet it uses "Root" (in the user's language) or "/", while
    the netlists of kicad-cli have nothing or the file name there.
    """
    if comp.sheet_path != "/":
        return comp.sheet_name
    present = fp.find_value("sheetname")
    if present and fp.find_value("path") == comp.path:
        return str(present)
    return "Root" if float(libtables.kicad_version()) < 9 else "/"


def _property_nodes(fp: SexpList, name: str) -> list[SexpList]:
    nodes = [p for p in fp.find_all("property") if len(p.children) > 2 and p.children[1] == name]
    legacy = {"Reference": "reference", "Value": "value"}.get(name)  # KiCad 7 and older
    return nodes + [
        t for t in fp.find_all("fp_text") if len(t.children) > 2 and t.children[1] == legacy]


def _property_text(fp: SexpList, name: str) -> str | None:
    """A property's text, or None if the footprint doesn't have it."""
    nodes = _property_nodes(fp, name)
    return str(nodes[0].children[2]) if nodes else None


def _set_property(fp: SexpList, name: str, value: str) -> str | None:
    """Set a property's text, adding it hidden if missing.

    Returns the previous text if it changed ("" for a new property), else None.
    """
    nodes = _property_nodes(fp, name)
    if nodes:
        old = str(nodes[0].children[2])
        for node in nodes:
            node.children[2] = QuotedString(value)
        return old if old != value else None
    if not value:
        return None
    if name == _FILTERS:
        _insert_ordered(fp, SexpList(["property", name, QuotedString(value)]))
        return ""
    side = str(fp.find_value("layer") or "F.Cu")[0]
    mirror = "(justify mirror)" if side == "B" else ""
    node = parse(
        f'(property "" "" (at 0 0 0) (unlocked yes) (layer "{side}.Fab") (hide yes) '
        f'(uuid "{pcb._new_uuid()}") (effects (font (size 1 1) (thickness 0.15)) {mirror}))')
    node.children[1:3] = [QuotedString(name), QuotedString(value)]
    _insert_ordered(fp, node)
    return ""


def _apply_component(fp: SexpList, comp: netlist.Component) -> dict:
    """Copy a symbol's texts, attributes and links to its footprint. Returns what changed."""
    changes: dict = {}
    for key, name, value in (("reference", "Reference", comp.ref), ("value", "Value", comp.value)):
        old = _set_property(fp, name, value)
        if old is not None:
            changes[key] = [old, value]
    _set_property(fp, "Footprint", str(fp.children[1]))
    fields = {}
    for name, value in comp.fields.items():
        if name and name not in _OWN_PROPERTIES:
            old = _set_property(fp, name, value)
            if old is not None:
                fields[name] = [old, value]
    if fields:
        changes["fields"] = fields
    if comp.footprint_filters:
        _set_property(fp, _FILTERS, comp.footprint_filters)
    for key, flag, on in (("dnp", "dnp", comp.dnp),
                          ("exclude_from_bom", "exclude_from_bom", not comp.in_bom)):
        if _set_flag(fp, flag, on):
            changes[key] = [not on, on]
    links = [("path", comp.path), ("sheetname", _sheet_name(fp, comp)), ("sheetfile", comp.sheet_file)]
    if any([_set_link(fp, tag, value) for tag, value in links]):
        changes["linked_to_symbol"] = True
    return changes
