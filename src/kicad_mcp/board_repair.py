"""Repair damage that older KiCad versions and other tools leave in board files."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from . import board_items as items
from .guard import BOARD, edits
from .sexp_parser import QuotedString, SexpList, load_design, write_file


@edits(BOARD)
def repair_uuids(file_path: str, dry_run: bool = False) -> dict[str, Any]:
    """Give every item on a board its own UUID.

    The first item with a UUID keeps it and later ones get new UUIDs. Groups
    are pointed at the new UUID when it is certain which item they mean.
    Returns what changed; the file is only written if something did, and
    never with dry_run.
    """
    root = load_design(file_path, BOARD)
    before: dict[str, list[tuple[SexpList, SexpList]]] = {}
    for parent, item in items.walk(root):
        before.setdefault(items.same_uuid_key(items.item_uuid(item)), []).append((parent, item))

    shared = {
        key: owners for key, owners in before.items() if len(owners) > 1 or key == items.NIL_UUID
    }
    renumbered: Counter[str] = Counter()
    for key, owners in shared.items():
        for _, item in owners if key == items.NIL_UUID else owners[1:]:
            _set_uuid(item, str(uuid.uuid4()))
            renumbered[_kind(item)] += 1

    remapped, unclear = _remap_groups(root, shared)
    warnings = [
        f"{where} contains UUID {member}, which {count} items it could mean shared. It now "
        "contains only the first of them; check the group in KiCad."
        for where, member, count in unclear
    ]
    exclusions = _excluded(file_path, shared)
    if exclusions:
        warnings.append(
            f"{exclusions} DRC exclusions in the .kicad_pro name a UUID that was shared. They "
            "now apply only to the first item that had it, so run DRC and check them."
        )
    if renumbered and not dry_run:
        write_file(file_path, root)
    return {
        "dry_run": dry_run,
        "shared_uuids": len(shared),
        "renumbered": sum(renumbered.values()),
        "renumbered_by_type": dict(renumbered.most_common()),
        "group_members_remapped": remapped,
        "warnings": warnings,
    }


def _kind(item: SexpList) -> str:
    tag = str(item.tag)
    return "footprint text or property" if tag in ("property", "fp_text") else tag


def _set_uuid(item: SexpList, new: str) -> None:
    """Replace an item's UUID, and the copy of it that a dimension's text has."""
    holders = [item, *item.find_all("gr_text")] if item.tag == "dimension" else [item]
    for holder in holders:
        node = items.uuid_node(holder)
        if node is not None:
            quoted = isinstance(node.children[1], QuotedString) or node.tag == "uuid"
            node.children[1] = QuotedString(new) if quoted else new


def _remap_groups(
    root: SexpList, shared: dict[str, list[tuple[SexpList, SexpList]]]
) -> tuple[int, list[tuple[str, str, int]]]:
    """Point group members at renumbered items.

    A group lies next to its members: on the board, or inside one footprint.
    That settles which item is meant unless several of those share the UUID.
    Returns the number remapped and (group, UUID, candidates) for the rest.
    """
    remapped = 0
    unclear: list[tuple[str, str, int]] = []
    for holder in [root, *root.find_all("footprint")]:
        for group in [*holder.find_all("group"), *holder.find_all("generated")]:
            members = group.find("members")
            for i, member in enumerate(members.children[1:] if members else [], start=1):
                nearby = [item for parent, item in shared.get(items.same_uuid_key(member), [])
                          if parent is holder and item is not group]
                if len(nearby) > 1:
                    name = (items.words(group) or [""])[0]
                    unclear.append((f"Group {name!r}", str(member), len(nearby)))
                elif nearby and items.item_uuid(nearby[0]) != str(member):
                    members.children[i] = QuotedString(items.item_uuid(nearby[0]))
                    remapped += 1
    return remapped, unclear


def _excluded(file_path: str, shared: dict[str, Any]) -> int:
    """Count the project's DRC exclusions that name one of these UUIDs."""
    try:
        project = json.loads(Path(file_path).with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        exclusions = project["board"]["design_settings"]["drc_exclusions"]
        return sum(
            any(items.same_uuid_key(part) in shared and part != items.NIL_UUID
                for part in str(entry).split("|")[3:])  # type|x|y|item|other item
            for entry in exclusions
        )
    except (OSError, ValueError, KeyError, TypeError):
        return 0
