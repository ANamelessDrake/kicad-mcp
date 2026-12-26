"""What KiCad itself sees on a board, for comparison with our own reading of the file."""

import json

from kicad_mcp import cli

_SCRIPT = '''
import json, pcbnew
board = pcbnew.LoadBoard(PATH)
mm = lambda v: round(v / 1e6, 6)
at = lambda p: [mm(p.x), mm(p.y)]
name = lambda layer: board.GetStandardLayerName(layer)
names = lambda lset: sorted(name(i) for i in lset.CuStack())
kinds = {pcbnew.VIATYPE_THROUGH: "through", pcbnew.VIATYPE_MICROVIA: "micro"}
uid = lambda item: item.m_Uuid.AsString()
out = {"traces": {}, "vias": {}, "zones": {}, "pads": [], "footprints": [], "groups": {}}
for t in board.GetTracks():
    if t.GetClass() == "PCB_VIA":
        out["vias"][uid(t)] = [at(t.GetPosition()), mm(t.GetFrontWidth() if hasattr(t, "GetFrontWidth") else t.GetWidth()), mm(t.GetDrillValue()),
            kinds.get(t.GetViaType(), "blind/buried"), [name(t.TopLayer()), name(t.BottomLayer())], t.GetNetname(),
            t.IsLocked()]
    else:
        out["traces"][uid(t)] = [at(t.GetStart()), at(t.GetEnd()), mm(t.GetWidth()),
            name(t.GetLayer()), t.GetNetname(), t.GetClass() == "PCB_ARC", t.IsLocked()]
for z in board.Zones():
    out["zones"][uid(z)] = [names(z.GetLayerSet()), z.GetZoneName(), z.GetAssignedPriority(),
        z.GetIsRuleArea(), z.GetNetname(), mm(z.GetLocalClearance() or 0),
        round(z.Outline().Area() / 1e12, 3), z.IsLocked()]
for f in board.GetFootprints():
    out["footprints"].append([uid(f), f.GetReference(), f.GetValue(), at(f.GetPosition()),
        round(f.GetOrientationDegrees(), 3), name(f.GetLayer()), f.IsLocked(), f.IsDNP(),
        f.GetPadCount(), f.IsExcludedFromBOM(), f.IsExcludedFromPosFiles()])
    for p in f.Pads():
        out["pads"].append([uid(p), p.GetNumber(), at(p.GetPosition()), at(p.GetSize()),
            sorted({mm(p.GetDrillSize().x), mm(p.GetDrillSize().y)} - {0}), p.GetNetname(),
            names(p.GetLayerSet()), round(p.GetOrientationDegrees() % 360, 3)])
for g in board.Groups():
    out["groups"][g.GetName()] = sorted(uid(i) for i in g.GetItems())
poly = pcbnew.SHAPE_POLY_SET()
out["outline_ok"] = (board.GetBoardPolygonOutlines(poly) if int(pcbnew.GetMajorMinorVersion().split(".")[0]) < 10
                     else board.GetBoardPolygonOutlines(poly, False))
out["outline_area"] = poly.Area() / 1e12
out["outlines"] = poly.OutlineCount()
out["cutouts"] = sum(poly.HoleCount(i) for i in range(poly.OutlineCount()))
out["thickness"] = mm(board.GetDesignSettings().GetBoardThickness())
print("DUMP" + json.dumps(out))
'''


def pcbnew_dump(path) -> dict:
    output = cli._run_pcbnew(f"PATH = {str(path)!r}\n{_SCRIPT}")
    return json.loads(output[output.index("DUMP") + 4:])
