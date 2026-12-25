"""A four-layer board with one of everything pcb_read reports."""

from pathlib import Path


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def footprint(ref: str, n: int, x: float, y: float, rotation: float = 0, extra: str = "",
              attr: str = "smd", pads: tuple[int, int] = (1, 2), net2: str = '2 "SIG"') -> str:
    """A 0603-sized part. n numbers its UUID; its pads get n * 10 + pads."""
    return f'''(footprint "Test:R_0603" {extra} (layer "F.Cu") (uuid "{uid(n)}") (at {x} {y} {rotation})
  (property "Reference" "{ref}" (at 0 -1.43 {rotation}) (layer "F.SilkS") (uuid "{uid(n * 10 + 8)}")
    (effects (font (size 1 1) (thickness 0.15))))
  (property "Value" "10K" (at 0 1.43 {rotation}) (layer "F.Fab") (uuid "{uid(n * 10 + 9)}")
    (effects (font (size 1 1) (thickness 0.15))))
  (attr {attr})
  (fp_rect (start -1.48 -0.73) (end 1.48 0.73) (stroke (width 0.05) (type solid)) (fill none)
    (layer "F.CrtYd") (uuid "{uid(n * 10 + 7)}"))
  (pad "1" smd roundrect (at -0.825 0 {rotation}) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask")
    (roundrect_rratio 0.25) (net 1 "GND") (uuid "{uid(n * 10 + pads[0])}"))
  (pad "2" smd roundrect (at 0.825 0 {rotation}) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask")
    (roundrect_rratio 0.25) (net {net2}) (uuid "{uid(n * 10 + pads[1])}"))
)'''


HEADER = '''(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")
(general (thickness 1.2) (legacy_teardrops no)) (paper "A4")
(layers (0 "F.Cu" signal) (1 "In1.Cu" power "ground") (2 "In2.Cu" signal) (31 "B.Cu" signal)
  (34 "B.Paste" user) (35 "F.Paste" user) (36 "B.SilkS" user "B.Silkscreen")
  (37 "F.SilkS" user "F.Silkscreen") (38 "B.Mask" user) (39 "F.Mask" user)
  (40 "Dwgs.User" user "User.Drawings") (44 "Edge.Cuts" user) (45 "Margin" user)
  (46 "B.CrtYd" user "B.Courtyard") (47 "F.CrtYd" user "F.Courtyard")
  (48 "B.Fab" user) (49 "F.Fab" user))
(setup (pad_to_mask_clearance 0))
(net 0 "") (net 1 "GND") (net 2 "SIG") (net 3 "VCC")
'''

SOCKET = f'''(footprint "Test:Socket" (layer "F.Cu") (uuid "{uid(300)}") (at 60 40 90)
  (property "Reference" "J1" (at 0 -3 90) (layer "F.SilkS") (uuid "{uid(3008)}")
    (effects (font (size 1 1) (thickness 0.15))))
  (property "Value" "Socket" (at 0 3 90) (layer "F.Fab") (uuid "{uid(3009)}")
    (effects (font (size 1 1) (thickness 0.15))))
  (attr through_hole)
  (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.05) (type solid)) (fill none)
    (layer "Edge.Cuts") (uuid "{uid(3007)}"))
  (pad "1" thru_hole oval (at -6 1 90) (size 2 3) (drill oval 1 2) (layers "*.Cu" "*.Mask")
    (net 3 "VCC") (uuid "{uid(3001)}"))
  (pad "" np_thru_hole circle (at 6 0 90) (size 3 3) (drill 3) (layers "*.Cu" "*.Mask")
    (uuid "{uid(3002)}")))'''

STROKE = "(stroke (width 0.15) (type default))"

# Outline: 100 x 60 with one rounded corner, a round cutout and one inside J1
EVERYTHING = HEADER + "\n".join([
    footprint("R1", 100, 20, 20, 30, extra="(locked yes)",
              attr="smd exclude_from_pos_files exclude_from_bom dnp"),
    footprint("R2", 200, 40, 20), SOCKET,
    f'(gr_line (start 0 0) (end 90 0) {STROKE} (layer "Edge.Cuts") (uuid "{uid(1)}"))',
    f'(gr_arc (start 90 0) (mid 97.071068 2.928932) (end 100 10) {STROKE} (layer "Edge.Cuts") (uuid "{uid(2)}"))',
    f'(gr_line (start 100 60) (end 100 10) {STROKE} (layer "Edge.Cuts") (uuid "{uid(3)}"))',
    f'(gr_line (start 100 60) (end 0 60) {STROKE} (layer "Edge.Cuts") (uuid "{uid(4)}"))',
    f'(gr_line (start 0 0) (end 0 60) {STROKE} (layer "Edge.Cuts") (uuid "{uid(5)}"))',
    f'(gr_circle (center 80 40) (end 85 40) {STROKE} (fill none) (layer "Edge.Cuts") (uuid "{uid(6)}"))',
    f'(gr_text "Rev \\"A\\"" (at 10 50 90) (locked yes) (layer "B.SilkS") (uuid "{uid(7)}") '
    '(effects (font (size 1.5 1.2) (thickness 0.2)) (justify left mirror)))',
    f'(gr_poly (pts (xy 1 1) (xy 3 1) (xy 3 3)) {STROKE} (fill solid) (layer "F.SilkS") (uuid "{uid(8)}"))',
    f'(segment (start 10 10) (end 20 10) (width 0.3) (layer "F.Cu") (net 2) (uuid "{uid(11)}"))',
    f'(arc (start 20 10) (mid 22 10.8) (end 23 13) (width 0.3) (locked yes) (layer "In2.Cu") (net 2) (uuid "{uid(12)}"))',
    f'(via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2) (uuid "{uid(21)}"))',
    f'(via blind (at 12 10) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 2) (uuid "{uid(22)}"))',
    f'(via blind (at 14 10) (size 0.6) (drill 0.3) (layers "In1.Cu" "In2.Cu") (net 2) (uuid "{uid(23)}"))',
    f'(via micro (at 16 10) (size 0.3) (drill 0.1) (layers "In2.Cu" "B.Cu") (locked yes) (net 2) (uuid "{uid(24)}"))',
    f'''(zone (net 1) (net_name "GND") (locked yes) (layers "F&B.Cu") (uuid "{uid(31)}") (name "pour")
      (hatch edge 0.5) (priority 3) (connect_pads yes (clearance 0.3)) (min_thickness 0.2)
      (filled_areas_thickness no) (fill (thermal_gap 0.4) (thermal_bridge_width 0.6))
      (polygon (pts (xy 1 1) (xy 50 1) (xy 50 59) (xy 1 59)))
      (polygon (pts (xy 5 30) (xy 9 30) (xy 9 34) (xy 5 34))))''',
    f'''(zone (net 0) (net_name "") (layers "*.Cu") (uuid "{uid(32)}") (name "antenna") (hatch edge 0.5)
      (connect_pads (clearance 0)) (min_thickness 0.25) (filled_areas_thickness no)
      (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed)
        (footprints allowed))
      (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))
      (polygon (pts (xy 85 50) (xy 95 50) (xy 95 58) (xy 85 58))))''',
]) + ")\n"


def write(path: Path, text: str = EVERYTHING) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)
