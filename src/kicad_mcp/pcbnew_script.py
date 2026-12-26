"""Questions about a board that KiCad's own code answers.

Runs in the Python that has the pcbnew module, which may not be the one the
server runs in, so this uses nothing else from kicad_mcp. See board_queries.
Never saves the board: edits go through the text of the file, which keeps the
parts that aren't touched as they are.
"""

import json
import math
from collections import Counter, defaultdict

import pcbnew


def mm(value):
    return round(value / 1e6, 6)


def iu(value):
    return int(round(value * 1e6))


def point(vector):
    return [mm(vector.x), mm(vector.y)]


def box(bounds):
    return [mm(bounds.GetLeft()), mm(bounds.GetTop()),
            mm(bounds.GetRight()), mm(bounds.GetBottom())]


def points_box(shape):
    """Return the box around a polygon's corners; BBox() of a courtyard is 0.05 mm too wide."""
    points = [p for i in range(shape.OutlineCount()) for p in corners(shape.Outline(i))]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def uuid(item):
    return item.m_Uuid.AsString()


def layer_name(board, layer):
    return board.GetStandardLayerName(layer)


def corners(outline, limit=60):
    if outline.PointCount() > limit:
        return None
    return [point(outline.CPoint(i)) for i in range(outline.PointCount())]


def board_shape(board):
    """The board's area with its cutouts, or None if the outline isn't closed."""
    shape = pcbnew.SHAPE_POLY_SET()
    # KiCad 10 wants to be told whether to make up an outline if there is none
    infer = () if int(pcbnew.GetMajorMinorVersion().split(".")[0]) < 10 else (False,)
    return shape if board.GetBoardPolygonOutlines(shape, *infer) and shape.OutlineCount() else None


def has_copper(zone):
    """Tell whether a zone holds filled copper. IsFilled is true for files that only say so."""
    return any(zone.HasFilledPolysForLayer(layer) and zone.GetFilledPolysList(layer).OutlineCount()
               for layer in zone.GetLayerSet().CuStack())


SIDES = ((pcbnew.F_CrtYd, "front"), (pcbnew.B_CrtYd, "back"))


# ── One footprint ───────────────────────────────────────────────────────────


def footprint(board, uuid_wanted):
    fp = next(f for f in board.GetFootprints() if uuid(f).lower() == uuid_wanted.lower())
    courtyards = []
    for layer, side in SIDES:
        area = fp.GetCourtyard(layer)
        if area.OutlineCount():
            courtyards.append({
                "side": side, "bounding_box": points_box(area),
                "area": round(area.Area() / 1e12, 4),
                "points": corners(area.Outline(0)) if area.OutlineCount() == 1 else None,
            })
    return {
        "bounding_box": box(fp.GetBoundingBox(False, False)),
        "bounding_box_with_text": box(fp.GetBoundingBox(True, False)),
        "courtyards": courtyards,
    }


# ── One net ─────────────────────────────────────────────────────────────────


class Groups:
    """Sets of connected things, merged as connections are found."""

    def __init__(self):
        self.parent = {}

    def find(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def join(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def connected_groups(board, net_code):
    """Group a net's pads by what copper connects, zone fills included.

    Returns the groups, and how many sets of tracks and vias reach no pad.
    """
    connectivity = board.GetConnectivity()
    groups = Groups()
    tracks = [t for t in board.GetTracks() if t.GetNetCode() == net_code]
    pads = [p for p in board.GetPads() if p.GetNetCode() == net_code]
    # Items are told apart by position in the list, not UUID: UUIDs may repeat
    for i, track in enumerate(tracks):
        groups.find(("track", i))
    index = {}
    for kind, found in (("track", tracks), ("pad", pads)):
        for i, item in enumerate(found):
            groups.find((kind, i))
            index[int(item.this)] = (kind, i)
    for kind, found in (("track", tracks), ("pad", pads)):
        for i, item in enumerate(found):
            linked = [*connectivity.GetConnectedPads(item), *connectivity.GetConnectedTracks(item)]
            for other in linked:
                key = index.get(int(other.this))
                if key:
                    groups.join((kind, i), key)
    # A zone's separate islands don't connect to each other, so look at each one
    for z, zone in enumerate(board.Zones()):
        if zone.GetIsRuleArea() or zone.GetNetCode() != net_code or not has_copper(zone):
            continue
        for layer in zone.GetLayerSet().CuStack():
            fill = zone.GetFilledPolysList(layer)
            for n in range(fill.OutlineCount()):
                island = fill.Subset(n, n + 1)
                bounds = island.BBox()
                for kind, found in (("track", tracks), ("pad", pads)):
                    for i, item in enumerate(found):
                        if (item.IsOnLayer(layer) and bounds.Intersects(item.GetBoundingBox())
                                and island.Collide(item.GetEffectiveShape(layer), 0)):
                            groups.join((kind, i), ("zone", z, layer, n))
    result = defaultdict(list)
    for i, pad in enumerate(pads):
        name = f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
        result[groups.find(("pad", i))].append(name)
    loose = {groups.find(("track", i)) for i in range(len(tracks))} - set(result)
    named = sorted((sorted(set(names)) for names in result.values()), key=lambda g: (-len(g), g))
    return named, len(loose)


def net(board, name):
    code = board.FindNet(name).GetNetCode()
    tracks = [t for t in board.GetTracks() if t.GetNetCode() == code]
    vias = [t for t in tracks if t.GetClass() == "PCB_VIA"]
    lengths, widths = Counter(), Counter()
    for track in tracks:
        if track.GetClass() != "PCB_VIA":
            lengths[layer_name(board, track.GetLayer())] += track.GetLength()
            widths[mm(track.GetWidth())] += track.GetLength()
    zones = [z for z in board.Zones() if z.GetNetCode() == code and not z.GetIsRuleArea()]
    groups, loose = connected_groups(board, code)
    netinfo = board.FindNet(name)
    return {
        "net_class": netinfo.GetNetClassName(),
        "pads": [
            {"pad": f"{p.GetParentFootprint().GetReference()}.{p.GetNumber()}",
             "x": mm(p.GetPosition().x), "y": mm(p.GetPosition().y),
             "layers": [layer_name(board, i) for i in p.GetLayerSet().CuStack()]
             if not p.HasHole() else ["*.Cu"]}
            for p in board.GetPads() if p.GetNetCode() == code],
        "traces": len(tracks) - len(vias),
        "vias": len(vias),
        "length": mm(sum(lengths.values())),
        "length_by_layer": {k: mm(v) for k, v in lengths.items()},
        "length_by_width": {str(k): mm(v) for k, v in sorted(widths.items())},
        "zones": [
            {"uuid": uuid(z), "name": z.GetZoneName(), "filled": has_copper(z),
             "layers": [layer_name(board, i) for i in z.GetLayerSet().CuStack()]}
            for z in zones],
        "connected": len(groups) <= 1,
        "pad_groups": groups,
        "loose_tracks": loose,
    }


# ── Statistics ──────────────────────────────────────────────────────────────


def statistics(board):
    shape = board_shape(board)
    connectivity = board.GetConnectivity()
    connectivity.RecalculateRatsnest()
    sides, kinds = Counter(), Counter()
    for fp in board.GetFootprints():
        sides["back" if fp.IsFlipped() else "front"] += 1
        attributes = fp.GetAttributes()
        kinds["smd" if attributes & pcbnew.FP_SMD else
              "through_hole" if attributes & pcbnew.FP_THROUGH_HOLE else "other"] += 1
        kinds["dnp"] += fp.IsDNP()
        kinds["locked"] += fp.IsLocked()
    lengths, vias, widths, drills = Counter(), Counter(), [], []
    traces = 0
    for track in board.GetTracks():
        if track.GetClass() == "PCB_VIA":
            vias[{pcbnew.VIATYPE_THROUGH: "through", pcbnew.VIATYPE_MICROVIA: "micro"}.get(
                track.GetViaType(), "blind_or_buried")] += 1
            drills.append(track.GetDrillValue())
        else:
            traces += 1
            lengths[layer_name(board, track.GetLayer())] += track.GetLength()
            widths.append(track.GetWidth())
    pads = Counter()
    for pad in board.GetPads():
        pads["through_hole" if pad.HasHole() else "smd"] += 1
        if pad.HasHole():
            drills.append(min(pad.GetDrillSize().x, pad.GetDrillSize().y))
    zones = [z for z in board.Zones() if not z.GetIsRuleArea()]
    outline = None
    if shape:
        bounds = shape.BBox()
        outline = {
            "bounding_box": box(bounds), "width": mm(bounds.GetWidth()),
            "height": mm(bounds.GetHeight()), "area": round(shape.Area() / 1e12, 3),
            "outlines": shape.OutlineCount(),
            "cutouts": sum(shape.HoleCount(i) for i in range(shape.OutlineCount())),
        }
    return {
        "board": outline,
        "thickness": mm(board.GetDesignSettings().GetBoardThickness()),
        "copper_layers": board.GetCopperLayerCount(),
        "footprints": {"total": len(board.GetFootprints()), **sides,
                       **{kind: n for kind, n in kinds.items() if n}},
        "pads": {"total": sum(pads.values()), **pads},
        "nets": board.GetNetCount() - 1,
        "traces": {"total": traces, "length": mm(sum(lengths.values())),
                   "length_by_layer": {k: mm(v) for k, v in lengths.items()},
                   "min_width": mm(min(widths)) if widths else None},
        "vias": {"total": sum(vias.values()), **vias},
        "min_drill": mm(min(drills)) if drills else None,
        "zones": {"total": len(zones), "unfilled": sum(not has_copper(z) for z in zones)},
        "rule_areas": len(board.Zones()) - len(zones),
        "unrouted_connections": connectivity.GetUnconnectedCount(False),
    }


# ── Placement ───────────────────────────────────────────────────────────────


def combine(operation, *others):
    """Run a polygon operation. Before KiCad 9 they need to be told how to simplify."""
    mode = getattr(pcbnew.SHAPE_POLY_SET, "PM_FAST", None)
    operation(*others) if mode is None else operation(*others, mode)


def placement(board):
    shape = board_shape(board)
    solid = pcbnew.SHAPE_POLY_SET()
    for i in range(shape.OutlineCount() if shape else 0):
        solid.AddOutline(shape.Outline(i))
    overlaps, outside, missing, areas = [], [], [], []
    for fp in board.GetFootprints():
        label = {"ref": fp.GetReference(), "uuid": uuid(fp)}
        found = [(side, fp.GetCourtyard(layer)) for layer, side in SIDES]
        found = [(side, area) for side, area in found if area.OutlineCount()]
        areas += [(label, side, area, area.BBox()) for side, area in found]
        if not found and not fp.AllowMissingCourtyard():
            missing.append(label)
        if shape is None:
            continue
        # A part that cuts its own opening in the board isn't checked against it
        cuts = any(g.GetLayer() == pcbnew.Edge_Cuts for g in fp.GraphicalItems())
        body = pcbnew.SHAPE_POLY_SET(found[0][1] if found else fp.GetBoundingHull())
        whole = body.Area()
        combine(body.BooleanSubtract, solid if cuts else shape)
        off = body.Area()
        if off > 1e6 and whole:  # more than a square micron
            outside.append({**label, "position": point(fp.GetPosition()),
                            "outside_percent": round(100 * off / whole, 1)})
    for i, (a, side, area_a, box_a) in enumerate(areas):
        for b, side_b, area_b, box_b in areas[i + 1:]:
            if side != side_b or a is b or not box_a.Intersects(box_b):
                continue
            common = pcbnew.SHAPE_POLY_SET(area_a)
            combine(common.BooleanIntersection, area_b)
            if common.Area() > 1e6:
                overlaps.append({"a": a, "b": b, "side": side,
                                 "area": round(common.Area() / 1e12, 4), "box": box(common.BBox())})
    return {"overlaps": overlaps, "outside": outside, "missing_courtyard": missing,
            "outline": "ok" if shape else "missing or not closed"}


# ── Stitching vias ──────────────────────────────────────────────────────────


class Obstacles:
    """Shapes to keep away from, sorted into squares so that few are tested per point."""

    CELL = 2_000_000

    def __init__(self):
        self.cells = defaultdict(list)

    def add(self, reason, shape, distance):
        """Keep points further than distance from shape."""
        bounds = shape.BBox()
        entry = (reason, shape, distance)
        for x in range((bounds.GetLeft() - distance) // self.CELL,
                       (bounds.GetRight() + distance) // self.CELL + 1):
            for y in range((bounds.GetTop() - distance) // self.CELL,
                           (bounds.GetBottom() + distance) // self.CELL + 1):
                self.cells[x, y].append(entry)

    def hit(self, spot):
        for reason, shape, distance in self.cells[spot.x // self.CELL, spot.y // self.CELL]:
            if shape.Collide(spot, distance):
                return reason
        return None


def find_obstacles(board, net_code, radius, hole_radius, clearance):
    settings = board.GetDesignSettings()
    probe = pcbnew.PCB_VIA(board)
    probe.SetNetCode(net_code)
    probe.SetWidth(2 * radius)
    base = max(probe.GetOwnClearance(pcbnew.F_Cu), settings.m_MinClearance, clearance)
    hole_gap = settings.m_HoleToHoleMin
    result = Obstacles()

    def hole(item):
        result.add("hole", item.GetEffectiveHoleShape(), hole_radius + hole_gap)

    for track in board.GetTracks():
        layer = track.GetLayer() if track.GetClass() != "PCB_VIA" else track.TopLayer()
        if track.GetNetCode() != net_code:
            gap = max(base, track.GetOwnClearance(layer))
            result.add("copper of another net", track.GetEffectiveShape(layer), radius + gap)
        if track.GetClass() == "PCB_VIA":
            hole(track)
    for pad in board.GetPads():
        layers = list(pad.GetLayerSet().CuStack())
        same = pad.GetNetCode() == net_code and net_code > 0
        bare = pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH and pad.GetSize() == pad.GetDrillSize()
        for layer in layers if not bare else ():
            gap = 0 if same else max(base, pad.GetOwnClearance(layer))
            result.add("pad" if same else "copper of another net",
                       pad.GetEffectiveShape(layer), radius + gap)
        if pad.HasHole():
            hole(pad)
            if not same:
                result.add("hole", pad.GetEffectiveHoleShape(),
                           radius + max(base, settings.m_HoleClearance))
    drawings = [*board.GetDrawings()]
    zones = [*board.Zones()]
    for fp in board.GetFootprints():
        drawings += [*fp.GraphicalItems(), fp.Reference(), fp.Value()]
        zones += [*fp.Zones()]
    for item in drawings:
        if item.IsOnCopperLayer():
            result.add("copper of another net", item.GetEffectiveShape(), radius + base)
    for zone in zones:
        if zone.GetIsRuleArea() and zone.GetDoNotAllowVias():
            result.add("rule area", zone.Outline(), radius)
    return result


def edge_segments(shape):
    """The straight pieces of a board's outline and cutouts."""
    for i in range(shape.OutlineCount()):
        lines = [shape.Outline(i), *(shape.Hole(i, n) for n in range(shape.HoleCount(i)))]
        for line in lines:
            points = [line.CPoint(n) for n in range(line.PointCount())]
            for a, b in zip(points, points[1:] + points[:1]):
                yield a.x, a.y, b.x, b.y


def distance_to_segment(x, y, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    squared = dx * dx + dy * dy
    along = max(0, min(1, ((x - x1) * dx + (y - y1) * dy) / squared)) if squared else 0
    return math.hypot(x - x1 - along * dx, y - y1 - along * dy)


def stitching(board, zone_uuid, spacing, size, drill, clearance):
    """Find where vias can go on a grid over a zone; see board_edit.add_stitching_vias."""
    settings = board.GetDesignSettings()
    zone = next(z for z in board.Zones() if uuid(z).lower() == zone_uuid.lower())
    net_code = zone.GetNetCode()
    radius, step = iu(size) // 2, iu(spacing)
    limits = {"size": (size, settings.m_ViasMinSize), "drill": (drill, settings.m_MinThroughDrill),
              "ring": ((size - drill) / 2, settings.m_ViasMinAnnularWidth)}
    too_small = {k: mm(low) for k, (value, low) in limits.items() if iu(value) < low}
    if too_small:
        return {"too_small": too_small}

    fills = defaultdict(list)  # layer -> this net's filled copper
    for other in board.Zones():
        if other.GetNetCode() == net_code and not other.GetIsRuleArea() and has_copper(other):
            for layer in other.GetLayerSet().CuStack():
                fills[layer].append((other.GetFilledPolysList(layer), uuid(other) == uuid(zone)))
    if not any(own for found in fills.values() for _, own in found):
        return {"unfilled": True}
    shape = board_shape(board)
    edges = list(edge_segments(shape)) if shape else []
    edge_gap = radius + max(settings.m_CopperEdgeClearance, iu(clearance))
    obstacles = find_obstacles(board, net_code, radius, iu(drill) // 2, iu(clearance))
    same_net_vias = [t.GetPosition() for t in board.GetTracks()
                     if t.GetClass() == "PCB_VIA" and t.GetNetCode() == net_code]
    rim = [(round(radius * math.cos(a * math.pi / 8)), round(radius * math.sin(a * math.pi / 8)))
           for a in range(16)]

    def covered(fill, x, y):
        return all(fill.Contains(pcbnew.VECTOR2I(x + dx, y + dy)) for dx, dy in [(0, 0), *rim])

    spots, skipped = [], Counter()
    bounds = zone.Outline().BBox()
    # Multiples of the spacing, so that running it again finds the same places
    for y in range(-(-bounds.GetTop() // step) * step, bounds.GetBottom() + 1, step):
        for x in range(-(-bounds.GetLeft() // step) * step, bounds.GetRight() + 1, step):
            spot = pcbnew.VECTOR2I(x, y)
            if not zone.Outline().Contains(spot):
                continue
            on = {layer: [own for fill, own in found if covered(fill, x, y)]
                  for layer, found in fills.items()}
            if not any(any(owns) for owns in on.values()):
                skipped["not on the zone's copper"] += 1
            elif sum(bool(owns) for owns in on.values()) < 2:
                skipped["no copper of this net on a second layer"] += 1
            elif any(math.hypot(x - v.x, y - v.y) < step / 2 for v in same_net_vias):
                skipped["near a via of this net"] += 1
            elif reason := obstacles.hit(spot):
                skipped[f"too close: {reason}"] += 1
            elif any(distance_to_segment(x, y, *edge) < edge_gap for edge in edges):
                skipped["too close: board edge"] += 1
            else:
                spots.append([mm(x), mm(y)])
    return {"spots": spots, "skipped": dict(skipped), "net": zone.GetNetname()}


def _hull(points):
    """The convex hull of (x, y) points (Andrew's monotone chain)."""
    points = sorted(set(points))
    halves = []
    for ordered in (points, points[::-1]):
        half = []
        for p in ordered:
            while len(half) > 1 and ((half[-1][0] - half[-2][0]) * (p[1] - half[-2][1])
                                     <= (half[-1][1] - half[-2][1]) * (p[0] - half[-2][0])):
                half.pop()
            half.append(p)
        halves += half[:-1]
    return halves


def _keep_off(board, polygon, layer):
    """Add a rule area that keeps tracks and vias out."""
    area = pcbnew.ZONE(board)
    area.SetIsRuleArea(True)
    area.SetDoNotAllowTracks(True)
    area.SetDoNotAllowVias(True)
    area.SetLayer(layer)
    area.AddPolygon(pcbnew.VECTOR_VECTOR2I([pcbnew.VECTOR2I(int(x), int(y)) for x, y in polygon]))
    board.Add(area)


def _copper_of(item, layer):
    """The outlines of a drawing, 0.01 mm wider to make up for corners and rounding.

    Converting a whole layer is the one way Python has in KiCad 8.
    """
    alone, shape = pcbnew.BOARD(), pcbnew.SHAPE_POLY_SET()
    copy = item.Duplicate()
    if hasattr(copy, "SetTextThickness"):
        copy.SetTextThickness(copy.GetTextThickness() + iu(0.02))
    elif hasattr(copy, "SetWidth"):
        copy.SetWidth(max(copy.GetWidth(), 0) + iu(0.02))
    alone.Add(copy)
    alone.ConvertBrdLayerToPolygonalContours(layer, shape)
    return shape


def export_dsn(board, output):
    """Export for the autorouter, with a fence around copper text and graphics.

    KiCad leaves these out, so tracks would run through them. Those with a net
    or on a pad get no fence, because the tracks of their net have to reach them.
    """
    drawings = list(board.GetDrawings())
    for fp in board.GetFootprints():
        drawings += list(fp.GraphicalItems()) + list(fp.GetFields())
    fences = []
    for item in drawings:
        layer = item.GetLayer()
        hidden = hasattr(item, "IsVisible") and not item.IsVisible()
        if not pcbnew.IsCopperLayer(layer) or hidden or getattr(item, "GetNetCode", int)() > 0:
            continue
        shape = _copper_of(item, layer)
        if any(pad.IsOnLayer(layer) and shape.Collide(pad.GetEffectiveShape(layer), 0)
               for pad in board.GetPads()):
            continue
        if item.GetClass() in ("PCB_SHAPE", "FP_SHAPE"):
            combine(shape.Fracture)  # a ring becomes one outline with a slit
        outlines = [[(p.x, p.y) for p in map(shape.Outline(i).CPoint,
                                             range(shape.Outline(i).PointCount()))]
                    for i in range(shape.OutlineCount())]
        if item.GetClass() not in ("PCB_SHAPE", "FP_SHAPE"):
            outlines = [_hull([p for o in outlines for p in o])]  # nothing fits between letters
        fences += [(outline, layer) for outline in outlines if len(outline) > 2]
    for outline, layer in fences:
        _keep_off(board, outline, layer)
    return {"exported": pcbnew.ExportSpecctraDSN(board, output), "fences": len(fences)}


QUERIES = {f.__name__: f
           for f in (footprint, net, statistics, placement, stitching, export_dsn)}


def main(request):
    """Answer {"query", "path", "args"} given as JSON; prints the answer after a marker."""
    request = json.loads(request)
    board = pcbnew.LoadBoard(request["path"])
    print("\nRESULT" + json.dumps(QUERIES[request["query"]](board, **request["args"])))
