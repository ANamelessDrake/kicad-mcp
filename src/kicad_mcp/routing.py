"""Route a board with Freerouting, and report how much of it got routed."""

from __future__ import annotations

import copy
import json
import logging
import math
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from . import board_queries, cli, freerouting, geometry, pcb, sync, validate
from .board_items import flag, item_uuid, xy
from .guard import BOARD, atomic_write_text, edits
from .project import copy_with_settings
from .sexp_parser import SexpList, load_design, parse_file, write_file

logger = logging.getLogger("kicad_mcp")

_TRACK_TAGS = ("segment", "arc", "via")
_MAX_LISTED_NETS = 50


@edits(BOARD, via_pcbnew=True)
def autoroute(
    file_path: str,
    freerouting_jar: str | None = None,
    timeout: int = 300,
    strategy: str = "freerouting",
    max_passes: int = 20,
    ignore_net_classes: list[str] | None = None,
    keep_existing_tracks: bool = False,
    refill_zones: bool = False,
) -> dict:
    """Route a PCB.

    Strategies:
    - "freerouting" (default): Freerouting (requires pcbnew + Java). "auto"
      is accepted as an alias. Failures are raised, never silently replaced
      by the simple router.
    - "simple": naive L-shaped routing with no obstacle avoidance; a
      starting point that needs DRC and manual cleanup. It always keeps
      existing tracks.

    keep_existing_tracks: leave unlocked tracks and vias exactly as they are.
        Otherwise Freerouting may move or replace them; locked ones always stay.
    refill_zones: refill copper zones around the new tracks before saving.

    Returns a dict whose "status" is "success" only if everything that was
    meant to be routed is connected, otherwise "incomplete".
    """
    validate.count(max_passes, "max_passes")
    validate.count(timeout, "timeout")

    if strategy in ("freerouting", "auto"):
        try:
            return _autoroute_freerouting(
                file_path, freerouting_jar, int(timeout), int(max_passes), ignore_net_classes,
                keep_existing_tracks, refill_zones)
        except RuntimeError as e:
            raise RuntimeError(
                f"Freerouting failed: {e} The board was not modified. "
                "Fix the issue above, or use strategy='simple' for rough L-shaped routing."
            ) from e
    if strategy == "simple":
        result = pcb._autoroute_simple(file_path)
        if refill_zones:
            result["zones_refilled"] = cli.fill_zones(file_path)["filled_zones"]
        return result
    raise ValueError(f"Unknown strategy {strategy!r}; use 'freerouting' or 'simple'.")


def _autoroute_freerouting(
    file_path: str, freerouting_jar: str | None, timeout: int, max_passes: int,
    ignore_net_classes: list[str] | None, keep_existing_tracks: bool, refill_zones: bool,
) -> dict:
    """Route a copy of the board, then take over its tracks and vias.

    The copy has no copper zones: KiCad exports them as Specctra planes,
    which Freerouting treats as obstacles for every other net. Everything but
    tracks and vias stays as it is in the board file.
    """
    root = load_design(file_path, BOARD)
    with tempfile.TemporaryDirectory(prefix="kicad_mcp_") as tmp_dir:
        before = _connectivity(copy_with_settings(file_path, root, Path(tmp_dir) / "before"))
        ignored = {net for net, name in before["classes"].items()
                   if name in (ignore_net_classes or ())}
        names = _net_names(root)

        def stays(item: SexpList) -> bool:
            return keep_existing_tracks or flag(item, "locked") or _net_of(item, names) in ignored

        work = copy.deepcopy(root)
        # Rule areas are zones too, but they must keep the router out
        work.children = [c for c in work.children if not _is_copper_zone(c)]
        for item in filter(stays, _tracks(work)):
            _lock(item)
        work_path = copy_with_settings(file_path, work, Path(tmp_dir) / "work")
        dsn, session = work_path.with_suffix(".dsn"), work_path.with_suffix(".ses")
        _export_dsn(work_path, dsn)
        if before["unrouted"]:
            run = freerouting.route(str(dsn), str(session), freerouting_jar, timeout, max_passes,
                                    ignore_net_classes)
        else:  # Freerouting would still move tracks around
            run = freerouting.RoutingRun(passes=0, timed_out=False, routed=False)
        routed = copy.deepcopy(root)
        if run.routed:
            cli.import_ses(str(work_path), str(session))
            _take_over_tracks(routed, parse_file(str(work_path)), stays)
        final = copy_with_settings(file_path, routed, Path(tmp_dir) / "after")
        after = _connectivity(final, save_filled=True)
        missing = _missing_connections(final) if after["unrouted"] else []
        if refill_zones:
            atomic_write_text(file_path, final.read_text(encoding="utf-8"))
        elif run.routed:
            write_file(file_path, routed)

    left = [e for e in missing if e["net"] not in ignored]
    skipped = [e for e in missing if e["net"] in ignored]
    unrouted = after["unrouted"] - sum(e["missing"] for e in skipped)

    result = {
        "status": "incomplete" if unrouted else "success",
        "method": "freerouting",
        "file": file_path,
        "before": {**_track_stats(root), "unrouted": before["unrouted"]},
        "after": {**_track_stats(routed), "unrouted": after["unrouted"]},
        "unrouted_nets": left[:_MAX_LISTED_NETS],
        "passes": run.passes,
        "timed_out": run.timed_out,
        "existing_tracks": "kept" if keep_existing_tracks else "may have been changed, except locked ones",
        "zones_refilled": bool(refill_zones),
    }
    if skipped:
        result["ignored_nets_unrouted"] = skipped[:_MAX_LISTED_NETS]
    notes = []
    if not run.routed:
        notes.append("There was nothing left to route.")
    if not geometry.edge_loops(root):
        notes.append("The board has no outline, so tracks were only kept near the footprints.")
    unknown = sorted(set(ignore_net_classes or ()) - set(before["classes"].values()))
    if unknown:
        notes.append(f"No net is in net class {', '.join(unknown)}, given in ignore_net_classes.")
    if unrouted:
        notes.append(f"{unrouted} connection(s) are still unrouted.")
        off_board = _parts_off_the_board(file_path)
        if off_board:
            more = f" and {len(off_board) - 10} more" if len(off_board) > 10 else ""
            notes.append(f"These parts are outside the board outline, where nothing is routed: "
                         f"{', '.join(off_board[:10])}{more}. Move them onto the board first.")
        elif run.timed_out:
            notes.append(f"Time ran out after {timeout} s; the partial result was kept. Run again "
                         "with a longer timeout to continue from it.")
        elif run.passes >= max_passes:
            notes.append("The pass limit was reached; more max_passes may route more.")
    if not refill_zones and any(map(_is_copper_zone, root.children)):
        notes.append("Zone fills are out of date; run pcb_fill_zones before DRC or export.")
    if notes:
        result["note"] = " ".join(notes)
    return result


# ── Board items ─────────────────────────────────────────────────────────────


def _is_copper_zone(node: object) -> bool:
    return isinstance(node, SexpList) and node.tag == "zone" and node.find("keepout") is None


def _tracks(root: SexpList) -> list[SexpList]:
    return [c for c in root.children if isinstance(c, SexpList) and c.tag in _TRACK_TAGS]


def _lock(item: SexpList) -> None:
    if not flag(item, "locked"):
        locked = item.find("locked")
        if locked:
            item.remove_child(locked)
        item.children.append(SexpList(["locked", "yes"]))


def _net_names(root: SexpList) -> dict[int, str]:
    return {int(n.children[1]): str(n.children[2]) for n in root.find_all("net")
            if len(n.children) > 2}


def _net_of(item: SexpList, names: dict[int, str]) -> str:
    net = item.find("net")
    return names.get(int(net.children[1]), "") if net else ""


def _take_over_tracks(
    root: SexpList, routed: SexpList, stays: Callable[[SexpList], bool],
) -> None:
    """Replace root's tracks and vias, except those that stay, by those of a routed copy.

    In the copy, those that stay are locked.
    """
    existing = _tracks(root)
    kept = [item for item in existing if stays(item)]
    known = {item_uuid(item) for item in existing}
    shapes = {_shape(item) for item in kept}
    names = _net_names(routed)
    new = []
    for item in _tracks(routed):
        if (item_uuid(item) in known and flag(item, "locked")) or _shape(item) in shapes:
            continue  # one of the kept ones
        net = item.find("net")
        if net:
            net.children[1] = pcb._ensure_net(root, _net_of(item, names))
        new.append(item)

    kept_ids = {id(item) for item in kept}
    removed = [item for item in existing if id(item) not in kept_ids]
    removed_ids = {id(item) for item in removed}
    children = [c for c in root.children if id(c) not in removed_ids]
    # KiCad writes tracks before zones and groups
    index = next((i for i, c in enumerate(children) if isinstance(c, SexpList)
                  and c.tag in ("zone", "group", "generated")), len(children))
    children[index:index] = new
    root.children = children
    sync.drop_members(root, {item_uuid(item) for item in removed})


def _shape(item: SexpList) -> tuple:
    """Geometry and layer of a track or via, the same whichever way it was drawn."""
    points = [tuple(round(float(v), 4) for v in node.children[1:3])
              for node in map(item.find, ("start", "mid", "end", "at")) if node]
    layers = item.find("layer") or item.find("layers")
    return item.tag, tuple(sorted(points)), tuple(sorted(map(str, layers.children[1:] if layers else ())))


def _track_stats(root: SexpList) -> dict:
    tracks = [c for c in _tracks(root) if c.tag != "via"]
    return {
        "tracks": len(tracks),
        "vias": len(_tracks(root)) - len(tracks),
        "length_mm": round(sum(map(_length, tracks)), 2),
    }


def _length(track: SexpList) -> float:
    start, mid, end = (xy(track.find(tag)) for tag in ("start", "mid", "end"))
    circle = geometry.arc_circle(start, mid, end) if mid else None
    if circle is None:
        return math.dist(start, end)
    _, radius, _, sweep = circle
    return radius * abs(sweep)


# ── Connections ─────────────────────────────────────────────────────────────


def _export_dsn(board: Path, dsn: Path) -> None:
    """Export a board to Specctra DSN for Freerouting. Raises RuntimeError if KiCad can't."""
    answer = board_queries.ask_kicad("export_dsn", str(board), cli.PCBNEW_TIMEOUT, output=str(dsn))
    if not answer["exported"]:
        raise RuntimeError("KiCad could not export the board as Specctra DSN. Every footprint "
                           "needs a reference that no other footprint has.")


def _parts_off_the_board(file_path: str) -> list[str]:
    """References of the footprints that lie entirely outside the board outline."""
    outside = board_queries.ask_kicad("placement", file_path)["outside"]
    return sorted(part["ref"] for part in outside if part["outside_percent"] >= 100)


def _connectivity(board: Path, save_filled: bool = False) -> dict:
    """Missing connections of a board as KiCad counts them, with zones freshly filled.

    Returns {"unrouted": count, "classes": {net: net class}}. save_filled
    keeps the filled zones in the file.
    """
    statements = (
        "import json\n"
        "zones = board.Zones()\n"
        "if len(zones):\n"
        "    pcbnew.ZONE_FILLER(board).Fill(zones)\n"
        "board.BuildConnectivity()\n"
        "print('connectivity', json.dumps({\n"
        "    'unrouted': board.GetConnectivity().GetUnconnectedCount(False),\n"
        "    'classes': {str(name): net.GetNetClassName()\n"
        "                for name, net in board.GetNetsByName().items()}}))\n"
    )
    if save_filled:
        out = cli._edit_with_pcbnew(str(board), statements, cli.PCBNEW_TIMEOUT)
    else:
        out = cli._run_pcbnew(f"import pcbnew\nboard = pcbnew.LoadBoard({str(board)!r})\n{statements}",
                              cli.PCBNEW_TIMEOUT)
    line = next(line for line in out.splitlines() if line.startswith("connectivity "))
    return json.loads(line.partition(" ")[2])


def _missing_connections(board: Path) -> list[dict]:
    """Unrouted connections by net, most first: [{net, missing, example: [item, item]}]."""
    try:
        violations = cli.run_drc(str(board))
    except RuntimeError as e:
        logger.warning("autoroute: can't list the unrouted nets: %s", e)
        return []
    root = parse_file(str(board))
    names = _net_names(root)
    nets = {}
    for item in [*root.children, *(p for fp in root.find_all("footprint") for p in fp.find_all("pad"))]:
        if isinstance(item, SexpList) and item.find("net"):
            nets[item_uuid(item)] = _net_of(item, names)
    counts: Counter[str] = Counter()
    examples: dict[str, list[str]] = {}
    for v in violations:
        if v.category == "unconnected" and v.items:
            net = next((nets[i.uuid] for i in v.items if i.uuid in nets), "")
            counts[net] += 1
            examples.setdefault(net, [i.description for i in v.items])
    return [{"net": net, "missing": n, "example": examples[net]} for net, n in counts.most_common()]
