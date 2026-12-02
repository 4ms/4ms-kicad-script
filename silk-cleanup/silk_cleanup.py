#!/usr/bin/env python3
"""silk_cleanup (Silk Cleanup): tidy a board's silkscreen so each part shows its ref, next to the part.

Two jobs:
  1. Field check: lists footprints that show more than their ref on silk (Value, other fields),
     whose ref is on another layer (e.g. Fab) or hidden, and can fix them so only the ref shows.
     Footprint artwork text (e.g. '-12V' on the Euro header) is not a field and is never touched.
  2. Ref placement: puts every visible ref next to its own part, off pads and other refs.

Works on a pcbnew BOARD, so the same code runs two ways:
  * KiCad action plugin "Silk Cleanup" (toolbar button in the PCB Editor; see __init__.py).
    One Ctrl+Z undoes it.
  * Command line on a CLOSED board (python3 silk_cleanup.py -h for all options):
        python3 silk_cleanup.py board.kicad_pcb --list-fields
        python3 silk_cleanup.py board.kicad_pcb --dry-run                       (report only)
        python3 silk_cleanup.py board.kicad_pcb --size 0.65 --min-size 0.6 -o out.kicad_pcb
        python3 silk_cleanup.py board.kicad_pcb --in-place --only-fix

How a ref is placed
  Candidate spots around the part's courtyard: above, below, left, right; centered, aligned to
  either end, or past the corner; gaps 0.1-3 mm; horizontal and vertical text.
  A spot is CLEAN if the text does not touch a pad / hole / mask opening, other silkscreen
  (outlines, pin-1 marks, artwork), another ref, or the board edge. Silk over copper and vias is fine.
  Among clean spots, cost goes up with: distance from its own part, sitting under ANOTHER part's
  body (Fab outline; a judgment call, see UNDER_LEVELS), sitting in another part's courtyard margin or
  in its own outline, being closer to another part than to its own, vertical text, off-center
  spots, shrunk text.
  If no clean spot exists the ref takes the least-bad one (HARD_WEIGHT: clip a silk line before
  covering a pad or another ref) and is reported (and selected in the plugin) to fix by hand.
  Search: best CANDS_KEPT spots per ref, simulated annealing from SA_SEEDS fixed seeds (best layout
  kept, same result every run), then clean-up passes.
  --only-fix leaves refs that are already clean where they are and only moves the others.

Text: justification becomes center/center. Height changes only with --size / --min-size (never
under the board's minimum text height). A ref moved from Fab to silk gets at least 0.15 mm stroke.
"""

import math
import sys

import pcbnew

# ---------------------------------------------------------------- settings (mm)
PAD_CLEAR = 0.15     # text to pad / mask opening / hole
SILK_CLEAR = 0.10    # text to other silkscreen lines and text
TEXT_CLEAR = 0.15    # text to another ref
EDGE_CLEAR = 0.30    # text to board edge
GAPS = (0.05, 0.15, 0.25, 0.40, 0.60, 0.80, 1.00, 1.40, 2.00, 3.00)   # gap from own part (Fab body + pads)
SLIDES = (0.0, -0.5, 0.5, -1.0, 1.0)  # along the side: 0 = centered, +-0.5 = aligned to an end, +-1 = past the corner
PASSES = 6            # final clean-up passes
CANDS_KEPT = 120      # best spots kept per ref for the search
SA_ITERS_PER_REF = 1500
SA_SEEDS = 4          # independent searches; the lowest-cost layout wins (same result every run)
SA_T_START, SA_T_END = 1000.0, 0.05   # hot enough to trade one hard collision for another

W_GAP = 6.0           # per mm of gap from own part (hand cleanup 2026-12-01: median 0.12 mm, 90% under 0.7 mm)
W_SIDE = {"top": 0.0, "bottom": 0.25, "left": 0.5, "right": 0.5}
W_SLIDE = 0.6         # per unit of slide
W_VERTICAL = 1.2      # vertical text on a squarish part (no long axis)
W_ACROSS = 1.5        # text across the part's long axis (hand cleanup: 3 of 4 refs run along the part)
LONG_AXIS = 1.2       # a part is "long" if one side is this many times the other
W_INSIDE_OWN = 6.0    # times fraction of text over its own part's body (Fab outline + pads)
W_OWN_SILK = 4.0      # touching its own part's silk outline (hand cleanup accepts this when crowded)
STROKE = 0.15         # silk stroke to aim for (4ms rules: 0.15 mm min line); KiCad caps the stroke at
STROKE_MAX = 0.25     # this fraction of the text height, so under 0.6 mm text the stroke is < 0.15
DEFAULT_REF_H = 1.2065  # 4ms footprints' default ref height: a ref still at it (and not centered) was never tidied
UNDER_LEVELS = {      # text over another part's BODY (Fab outline, e.g. between an op-amp's pin rows), x HARD.
    "avoid": 4.0,     #   as bad as covering a pad
    "prefer-not": 1.5,  # default: worse than clipping a silk line, better than covering a pad
    "allow": 0.3,     #   only a small nudge away
}
W_OTHER_BODY = 6.0    # text only in another part's courtyard margin (around the body)
W_AMBIG = 4.0         # per mm the text is closer to another part than to its own
W_AMBIG_FLAT = 2.0
W_VIA = 0.0           # per via under the text (silk over copper/vias is fine at 4ms; 0 = ignore vias)
W_SHRINK = 1.2        # per 0.05 mm of text height given up (only with min_size)
SHRINK_STEP = 0.05
HARD = 1000.0
MOVE_COST = 300.0     # only_fix: staying put is this much cheaper, so a ref moves only for a clear gain
REF_NEAR = 0.15       # another ref closer than TEXT_CLEAR but not overlapping (fraction of a ref hit)         # cost of one hard collision (only used when nothing clean exists)

CELL = 1.0            # spatial grid cell, mm


def mm(v):
    return v / 1e6


def iu(v):
    return int(round(v * 1e6))


# ---------------------------------------------------------------- geometry (mm, rect = x0, y0, x1, y1)
def rect_gap(a, b):
    """Distance between two rects (0 if they touch/overlap)."""
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def rect_overlap_area(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if (w > 0 and h > 0) else 0.0


def pt_seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def pt_rect_dist(px, py, r):
    dx = max(r[0] - px, 0.0, px - r[2])
    dy = max(r[1] - py, 0.0, py - r[3])
    return math.hypot(dx, dy)


def seg_hits_rect(ax, ay, bx, by, r):
    """Liang-Barsky: does segment a-b cross rect r?"""
    t0, t1 = 0.0, 1.0
    dx, dy = bx - ax, by - ay
    for p, q in ((-dx, ax - r[0]), (dx, r[2] - ax), (-dy, ay - r[1]), (dy, r[3] - ay)):
        if p == 0:
            if q < 0:
                return False
        else:
            t = q / p
            if p < 0:
                if t > t1:
                    return False
                t0 = max(t0, t)
            else:
                if t < t0:
                    return False
                t1 = min(t1, t)
    return True


def seg_rect_dist(ax, ay, bx, by, r):
    if seg_hits_rect(ax, ay, bx, by, r):
        return 0.0
    d = min(pt_rect_dist(ax, ay, r), pt_rect_dist(bx, by, r))
    for cx, cy in ((r[0], r[1]), (r[2], r[1]), (r[0], r[3]), (r[2], r[3])):
        d = min(d, pt_seg_dist(cx, cy, ax, ay, bx, by))
    return d


def pt_in_poly(px, py, pts):
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > py) != (yj > py) and px < (xj - xi) * (py - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


# ---------------------------------------------------------------- obstacles
class Obs:
    """kind: pad | silk | text | edge | via.  geom: ('rect', r) | ('seg', ax, ay, bx, by, radius) | ('poly', pts)."""
    __slots__ = ("kind", "geom", "bbox", "owner")

    def __init__(self, kind, geom, owner=None):
        self.kind = kind
        self.geom = geom
        self.owner = owner   # footprint the silk belongs to (None = board-level)
        g = geom
        if g[0] == "rect":
            self.bbox = g[1]
        elif g[0] == "seg":
            r = g[5]
            self.bbox = (min(g[1], g[3]) - r, min(g[2], g[4]) - r, max(g[1], g[3]) + r, max(g[2], g[4]) + r)
        else:
            xs = [p[0] for p in g[1]]
            ys = [p[1] for p in g[1]]
            self.bbox = (min(xs), min(ys), max(xs), max(ys))

    def hits(self, r, clear):
        g = self.geom
        if g[0] == "rect":
            b = g[1]
            return not (r[2] + clear <= b[0] or b[2] + clear <= r[0] or r[3] + clear <= b[1] or b[3] + clear <= r[1])
        if g[0] == "seg":
            return seg_rect_dist(g[1], g[2], g[3], g[4], r) < g[5] + clear
        pts = g[1]
        n = len(pts)
        for i in range(n):
            a, b = pts[i], pts[(i + 1) % n]
            if seg_rect_dist(a[0], a[1], b[0], b[1], r) < clear:
                return True
        return pt_in_poly((r[0] + r[2]) / 2, (r[1] + r[3]) / 2, pts)


class Grid:
    def __init__(self):
        self.cells = {}

    def _span(self, b, pad=0.0):
        return (int(math.floor((b[0] - pad) / CELL)), int(math.floor((b[1] - pad) / CELL)),
                int(math.floor((b[2] + pad) / CELL)), int(math.floor((b[3] + pad) / CELL)))

    def add(self, key, bbox):
        x0, y0, x1, y1 = self._span(bbox)
        for ix in range(x0, x1 + 1):
            for iy in range(y0, y1 + 1):
                self.cells.setdefault((ix, iy), set()).add(key)

    def remove(self, key, bbox):
        x0, y0, x1, y1 = self._span(bbox)
        for ix in range(x0, x1 + 1):
            for iy in range(y0, y1 + 1):
                s = self.cells.get((ix, iy))
                if s:
                    s.discard(key)

    def query(self, r, pad):
        x0, y0, x1, y1 = self._span(r, pad)
        out = set()
        for ix in range(x0, x1 + 1):
            for iy in range(y0, y1 + 1):
                s = self.cells.get((ix, iy))
                if s:
                    out |= s
        return out


def _pts(chain):
    return [(mm(chain.CPoint(i).x), mm(chain.CPoint(i).y)) for i in range(chain.PointCount())]


def _bbox_rect(item):
    b = item.GetBoundingBox()
    return (mm(b.GetLeft()), mm(b.GetTop()), mm(b.GetRight()), mm(b.GetBottom()))


def text_rect(t):
    """Ink extents of a text (KiCad's GetBoundingBox adds a margin around the strokes)."""
    try:
        bb = t.GetEffectiveTextShape().BBox()
        return (mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom()))
    except Exception:
        return _bbox_rect(t)


def _const(*names):
    for n in names:
        if hasattr(pcbnew, n):
            return getattr(pcbnew, n)
    return None


S_SEG = _const("SHAPE_T_SEGMENT")
S_RECT = _const("SHAPE_T_RECTANGLE", "SHAPE_T_RECT")
S_CIRCLE = _const("SHAPE_T_CIRCLE")
S_ARC = _const("SHAPE_T_ARC")
S_POLY = _const("SHAPE_T_POLY")


def shape_obstacles(sh, kind="silk"):
    """PCB_SHAPE -> list of Obs (outline strokes as capsules, filled areas as polygons)."""
    out = []
    r = mm(sh.GetWidth()) / 2.0
    st = sh.GetShape()
    filled = sh.IsFilled() if hasattr(sh, "IsFilled") else False

    def ring(pts):
        n = len(pts)
        for i in range(n):
            a, b = pts[i], pts[(i + 1) % n]
            out.append(Obs(kind, ("seg", a[0], a[1], b[0], b[1], r)))
        if filled and n >= 3:
            out.append(Obs(kind, ("poly", pts)))

    try:
        if st == S_SEG:
            a, b = sh.GetStart(), sh.GetEnd()
            out.append(Obs(kind, ("seg", mm(a.x), mm(a.y), mm(b.x), mm(b.y), r)))
        elif st == S_RECT:
            ring([(mm(p.x), mm(p.y)) for p in sh.GetRectCorners()])
        elif st == S_CIRCLE:
            c, rad = sh.GetCenter(), mm(sh.GetRadius())
            cx, cy = mm(c.x), mm(c.y)
            ring([(cx + rad * math.cos(2 * math.pi * i / 24), cy + rad * math.sin(2 * math.pi * i / 24)) for i in range(24)])
        elif st == S_ARC:
            c, s = sh.GetCenter(), sh.GetStart()
            cx, cy, sx, sy = mm(c.x), mm(c.y), mm(s.x), mm(s.y)
            rad = math.hypot(sx - cx, sy - cy)
            a0 = math.atan2(sy - cy, sx - cx)
            sweep = math.radians(sh.GetArcAngle().AsDegrees())
            n = max(2, int(abs(sweep) / (math.pi / 12)) + 1)
            pts = [(cx + rad * math.cos(a0 + sweep * i / n), cy + rad * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]
            for a, b in zip(pts, pts[1:]):
                out.append(Obs(kind, ("seg", a[0], a[1], b[0], b[1], r)))
        elif st == S_POLY:
            ps = sh.GetPolyShape()
            for i in range(ps.OutlineCount()):
                ring(_pts(ps.Outline(i)))
        else:
            out.append(Obs(kind, ("rect", _bbox_rect(sh))))
    except Exception:
        out = [Obs(kind, ("rect", _bbox_rect(sh)))]
    return out


def pad_obstacle(pad, layer):
    try:
        ang = pad.GetOrientationDegrees() % 90.0
    except Exception:
        ang = 0.0
    if abs(ang) < 1e-6 or abs(ang - 90.0) < 1e-6:
        return Obs("pad", ("rect", _bbox_rect(pad)))
    try:
        ps = pad.GetEffectivePolygon(layer, pcbnew.ERROR_INSIDE)
        return Obs("pad", ("poly", _pts(ps.Outline(0))))
    except Exception:
        return Obs("pad", ("rect", _bbox_rect(pad)))


# ---------------------------------------------------------------- the placer
class RefItem:
    __slots__ = ("fp", "text", "side", "body", "has_crtyd", "dims", "rect", "orig", "cands", "status", "cost", "angle", "label", "size0", "ci", "stay", "tight", "big")


class SilkCleanup:
    def __init__(self, board, refs=None, side=None, keep_angle=False, size=None, min_size=None,
                 under="prefer-not", only_fix=False, log=print, large_size=None):
        """size: set every moved ref to this text height (mm). min_size: a ref that has no clean spot
        may shrink in 0.05 mm steps down to this height (mm). Thickness is kept."""
        self.b = board
        self.w_under = UNDER_LEVELS[under]
        self.only_fix = only_fix   # True: leave refs that are already clean where they are
        self.size = size
        self.min_size = min_size
        self.large_size = large_size   # text height for panel parts (footprints with a Panel Type/Name field)
        try:
            self.board_min_thick = mm(board.GetDesignSettings().m_MinSilkTextThickness)
        except Exception:
            self.board_min_thick = 0.0
        self.notes = []
        try:  # never go under the board's own DRC minimum text height
            self.board_min = mm(board.GetDesignSettings().m_MinSilkTextHeight)
        except Exception:
            self.board_min = 0.0
        if self.min_size is not None and self.min_size < self.board_min:
            self.min_size = round(self.board_min + 0.0005, 3)
        if self.size is not None and self.size < self.board_min:
            self.notes.append("text height %.2f is under the board's min %.2f (Board Setup): using %.2f" % (self.size, self.board_min, self.board_min))
            self.size = round(self.board_min + 0.0005, 3)
        if self.large_size is not None and self.large_size < self.board_min:
            self.large_size = round(self.board_min + 0.0005, 3)
        self.log = log
        self.keep_angle = keep_angle
        self.only_refs = set(refs) if refs else None
        self.only_side = side  # 'F' | 'B' | None
        self.items = []
        self.static = {"F": Grid(), "B": Grid()}
        self.static_obs = {"F": [], "B": []}
        self.vias = {"F": [], "B": []}
        self.via_grid = {"F": Grid(), "B": Grid()}
        self.bodies = {"F": [], "B": []}   # (rect, item index or -1)
        self.body_grid = {"F": Grid(), "B": Grid()}
        self.texts = {"F": Grid(), "B": Grid()}
        self.fixed = {"F": [], "B": []}           # refs left in place by only_fix
        self.fixed_grid = {"F": Grid(), "B": Grid()}
        self.edge_polys = []

    # -------------------------------------------------- collect
    def collect(self):
        b = self.b
        silk = {"F": pcbnew.F_SilkS, "B": pcbnew.B_SilkS}
        cu = {"F": pcbnew.F_Cu, "B": pcbnew.B_Cu}
        mask = {"F": pcbnew.F_Mask, "B": pcbnew.B_Mask}
        crt = {"F": pcbnew.F_CrtYd, "B": pcbnew.B_CrtYd}

        def add_static(side, o):
            self.static_obs[side].append(o)
            self.static[side].add(len(self.static_obs[side]) - 1, o.bbox)

        def side_of_layer(layer):
            if layer == pcbnew.F_SilkS:
                return "F"
            if layer == pcbnew.B_SilkS:
                return "B"
            return None

        # board outline
        ps = pcbnew.SHAPE_POLY_SET()
        try:
            got = b.GetBoardPolygonOutlines(ps, True)
        except TypeError:
            got = b.GetBoardPolygonOutlines(ps)
        if got:
            for i in range(ps.OutlineCount()):
                pts = _pts(ps.Outline(i))
                self.edge_polys.append(pts)
                for s in ("F", "B"):
                    n = len(pts)
                    for k in range(n):
                        a, c = pts[k], pts[(k + 1) % n]
                        add_static(s, Obs("edge", ("seg", a[0], a[1], c[0], c[1], 0.0)))
                for h in range(ps.HoleCount(i)):
                    hp = _pts(ps.Hole(i, h))
                    for s in ("F", "B"):
                        add_static(s, Obs("edge", ("poly", hp)))

        # board-level silk
        for d in b.GetDrawings():
            s = side_of_layer(d.GetLayer())
            if not s:
                continue
            if isinstance(d, pcbnew.PCB_SHAPE):
                for o in shape_obstacles(d):
                    add_static(s, o)
            elif hasattr(d, "IsVisible") and d.IsVisible():
                add_static(s, Obs("silk", ("rect", text_rect(d))))

        # vias (soft)
        for t in b.GetTracks():
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                rr = mm(t.GetWidth(pcbnew.F_Cu) if _takes_layer(t) else t.GetWidth()) / 2.0
                rect = (mm(p.x) - rr, mm(p.y) - rr, mm(p.x) + rr, mm(p.y) + rr)
                for s in ("F", "B"):
                    if t.IsOnLayer(cu[s]):
                        self.vias[s].append(rect)
                        self.via_grid[s].add(len(self.vias[s]) - 1, rect)

        # footprints
        for fp in b.GetFootprints():
            fside = "B" if fp.GetLayer() == pcbnew.B_Cu else "F"
            # pads, both sides as relevant
            for pad in fp.Pads():
                for s in ("F", "B"):
                    if pad.IsOnLayer(cu[s]) or pad.IsOnLayer(mask[s]) or pad.HasHole():
                        add_static(s, pad_obstacle(pad, cu[s]))
            # silk graphics + silk texts of the footprint
            for g in fp.GraphicalItems():
                s = side_of_layer(g.GetLayer())
                if not s:
                    continue
                if isinstance(g, pcbnew.PCB_SHAPE):
                    for o in shape_obstacles(g):
                        o.owner = fp
                        add_static(s, o)
                elif (not hasattr(g, "IsVisible")) or g.IsVisible():
                    add_static(s, Obs("silk", ("rect", text_rect(g)), fp))
            # fields other than the ref (value, user fields) visible on silk
            ref = fp.Reference()
            for f in _fields(fp):
                if f.IsReference() if hasattr(f, "IsReference") else (f.GetText() == ref.GetText() and f.GetLayer() == ref.GetLayer()):
                    continue
                s = side_of_layer(f.GetLayer())
                if s and f.IsVisible():
                    add_static(s, Obs("silk", ("rect", text_rect(f))))

            # courtyard -> body rect
            body, has_crtyd = None, False
            try:
                cy = fp.GetCourtyard(crt[fside])
                if cy.OutlineCount():
                    bb = cy.BBox()
                    body = (mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom()))
                    has_crtyd = True
            except Exception:
                pass
            if body is None:
                try:
                    bb = fp.GetBoundingBox(False, False)
                except TypeError:
                    bb = fp.GetBoundingBox()
                body = (mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom()))

            # the ref
            rs = side_of_layer(ref.GetLayer())
            movable = (rs is not None and ref.IsVisible() and ref.GetText().strip() != ""
                       and (self.only_side is None or rs == self.only_side)
                       and (self.only_refs is None or fp.GetReference() in self.only_refs))
            idx = -1
            if movable:
                it = RefItem()
                it.fp, it.text, it.side, it.body, it.has_crtyd = fp, ref, rs, body, has_crtyd
                it.tight = self._tight_rect(fp, fside) or body
                names = {f.GetName() for f in _fields(fp)}
                it.big = bool(names & {"Panel Type", "Panel Name"})
                it.orig = (ref.GetPosition(), ref.GetTextAngle(), ref.GetHorizJustify(), ref.GetVertJustify())
                it.rect, it.status, it.cost, it.stay = None, "", 0.0, None
                self.items.append(it)
                idx = len(self.items) - 1
            elif rs is not None and ref.IsVisible():
                add_static(rs, Obs("text", ("rect", text_rect(ref))))
            if has_crtyd:
                self.bodies[fside].append((body, idx, fp, self._fab_rect(fp, fside) or body))
                self.body_grid[fside].add(len(self.bodies[fside]) - 1, body)

    @classmethod
    def _tight_rect(cls, fp, side):
        """The part itself: Fab outline + pads (the courtyard adds a margin a hand-placed ref often sits in)."""
        r = cls._fab_rect(fp, side)
        for pad in fp.Pads():
            b = _bbox_rect(pad)
            r = b if r is None else (min(r[0], b[0]), min(r[1], b[1]), max(r[2], b[2]), max(r[3], b[3]))
        return r

    @staticmethod
    def _fab_rect(fp, side):
        """Package body = bbox of the footprint's Fab-layer outline (None if it has none)."""
        fab = pcbnew.F_Fab if side == "F" else pcbnew.B_Fab
        r = None
        for g in fp.GraphicalItems():
            if g.GetLayer() == fab and isinstance(g, pcbnew.PCB_SHAPE):
                b = _bbox_rect(g)
                r = b if r is None else (min(r[0], b[0]), min(r[1], b[1]), max(r[2], b[2]), max(r[3], b[3]))
        return r

    def under_parts(self, it, r):
        """Number of OTHER parts whose body (Fab outline) the text sits on."""
        n = 0
        for k in self.body_grid[it.side].query(r, 0.0):
            body, idx, fp, fab = self.bodies[it.side][k]
            if fp is not it.fp and rect_overlap_area(r, fab) > 0.01:
                n += 1
        return n

    # -------------------------------------------------- text size per angle
    def measure(self):
        for it in self.items:
            t = it.text
            t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_CENTER)
            t.SetVertJustify(pcbnew.GR_TEXT_V_ALIGN_CENTER)
            it.dims = {}
            angles = (it.orig[1].AsDegrees() % 180.0,) if self.keep_angle else (0.0, 90.0)
            h0, w0 = mm(t.GetTextHeight()), mm(t.GetTextWidth())
            it.size0 = (self.large_size if (it.big and self.large_size) else None) or self.size or h0
            sizes = [it.size0]
            if self.min_size and self.min_size < it.size0:
                k = 1
                while it.size0 - k * SHRINK_STEP > self.min_size + 1e-6:
                    sizes.append(round(it.size0 - k * SHRINK_STEP, 3))
                    k += 1
                sizes.append(self.min_size)
            for sz in sizes:
                t.SetTextSize(pcbnew.VECTOR2I(iu(w0 * sz / h0), iu(sz)))
                for a in angles:
                    t.SetTextAngle(pcbnew.EDA_ANGLE(a, pcbnew.DEGREES_T))
                    p = t.GetPosition()
                    r = text_rect(t)
                    w, h = r[2] - r[0], r[3] - r[1]
                    off = ((r[0] + r[2]) / 2 - mm(p.x), (r[1] + r[3]) / 2 - mm(p.y))
                    it.dims[(a, sz)] = (w, h, off, iu(w0 * sz / h0), iu(sz))
            t.SetTextSize(pcbnew.VECTOR2I(iu(w0), iu(h0)))

    # -------------------------------------------------- candidates
    def candidates(self, it):
        """Return [(static_cost, rect, angle, label)] sorted by static cost."""
        bx0, by0, bx1, by1 = it.tight
        bw, bh = bx1 - bx0, by1 - by0
        long_h = bw >= LONG_AXIS * bh
        long_v = bh >= LONG_AXIS * bw
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        out = []
        for key, (w, h, _o, _w, _h) in it.dims.items():
            a, sz = key
            is_v = (a % 180) > 45
            if self.keep_angle:
                vert = 0.0
            elif long_h or long_v:   # along the part's long axis, like the hand cleanup
                vert = W_ACROSS if (is_v != long_v) else 0.0
            else:
                vert = W_VERTICAL if is_v else 0.0
            vert += W_SHRINK * round((it.size0 - sz) / SHRINK_STEP, 3)
            for g in GAPS:
                for sl in SLIDES:
                    for side in ("top", "bottom", "left", "right"):
                        if side in ("top", "bottom"):
                            x = cx + sl * (bw / 2 + w / 2) if abs(sl) == 1.0 else cx + sl * max(bw - w, 0.0)
                            y = by0 - g - h / 2 if side == "top" else by1 + g + h / 2
                        else:
                            y = cy + sl * (bh / 2 + h / 2) if abs(sl) == 1.0 else cy + sl * max(bh - h, 0.0)
                            x = bx0 - g - w / 2 if side == "left" else bx1 + g + w / 2
                        r = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
                        cost = W_GAP * rect_gap(r, it.tight) + W_SIDE[side] + W_SLIDE * abs(sl) + vert
                        out.append((cost, r, key, side))
            # inside own body (fallback, centered)
            r = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            out.append((vert + W_INSIDE_OWN, r, key, "inside"))
            # only_fix: where it is now (same orientation and size only)
            stay = getattr(it, "stay", None)
            if stay and abs(a - stay[2]) < 0.5 and abs(sz - stay[3]) < 0.001:
                r = (stay[0] - w / 2, stay[1] - h / 2, stay[0] + w / 2, stay[1] + h / 2)
                out.append((W_GAP * rect_gap(r, it.tight) + vert - MOVE_COST, r, key, "stay"))
        # dedupe (slides collapse to the same spot on small parts)
        seen, uniq = set(), []
        for c in sorted(out, key=lambda c: c[0]):
            k = (round(c[1][0], 3), round(c[1][1], 3), c[2])
            if k not in seen:
                seen.add(k)
                uniq.append(c)
        return uniq

    # -------------------------------------------------- evaluation
    # Weighted collisions, used when a ref has no clean spot. Worst: ON a pad, ON another ref,
    # under another part's body (see UNDER_LEVELS). Clipping a silk line is the cheapest way out;
    # only being near a pad (inside PAD_CLEAR) is cheaper still.
    HARD_WEIGHT = {"ref": 8.0, "pad": 4.0, "pad_near": 0.5, "edge": 2.0, "silk": 1.0, "text": 1.0,
                   "own_silk": W_OWN_SILK / HARD}   # own outline: a small soft cost, not a collision

    def hard_hits(self, it, r, me, stop_at_one):
        """Weighted collisions. Static obstacles count once per KIND hit (a ref crossing a part
        outline is one silk hit, not one per line segment); other refs count one by one."""
        s = it.side
        # board outline: center must be inside an outline
        if self.edge_polys and not any(pt_in_poly((r[0] + r[2]) / 2, (r[1] + r[3]) / 2, p) for p in self.edge_polys):
            return 99.0
        n = self.HARD_WEIGHT["ref"] * self.ref_conflicts(me, r) if me is not None else 0.0
        if n and stop_at_one:
            return n
        kinds = set()
        obs = self.static_obs[s]
        for k in self.static[s].query(r, 0.35):
            o = obs[k]
            clear = {"pad": PAD_CLEAR, "silk": SILK_CLEAR, "text": TEXT_CLEAR, "edge": EDGE_CLEAR}.get(o.kind, 0.0)
            if o.kind == "pad" and "pad" in kinds:
                continue
            if o.kind == "silk" and o.owner is not None and o.owner is it.fp:
                if o.hits(r, 0.0):
                    kinds.add("own_silk")
                continue
            if o.hits(r, clear):
                kinds.add("pad" if o.kind == "pad" and o.hits(r, 0.0) else ("pad_near" if o.kind == "pad" else o.kind))
                if stop_at_one:
                    break
        if "pad" in kinds:
            kinds.discard("pad_near")
        self.last_kinds = kinds
        return n + sum(self.HARD_WEIGHT.get(k, 1.0) for k in kinds)

    def soft_cost(self, it, r, me):
        s = it.side
        cost = 0.0
        area = (r[2] - r[0]) * (r[3] - r[1])
        cost += W_INSIDE_OWN * rect_overlap_area(r, it.tight) / area
        d_own = rect_gap(r, it.tight)
        d_other = 1e9
        for k in self.body_grid[s].query(r, d_own + 0.6):
            body, idx, fp, fab = self.bodies[s][k]
            if fp is it.fp:
                continue
            if rect_overlap_area(r, fab) > 0.01:
                cost += HARD * self.w_under
                continue
            if rect_overlap_area(r, body) > 0.01:
                cost += W_OTHER_BODY
            d_other = min(d_other, rect_gap(r, fab))
        if d_other < d_own + 0.15:
            cost += W_AMBIG_FLAT + W_AMBIG * (d_own + 0.15 - d_other)
        for k in (self.via_grid[s].query(r, 0.0) if W_VIA else ()):
            if rect_overlap_area(r, self.vias[s][k]) > 0:
                cost += W_VIA
        return cost

    # -------------------------------------------------- optimisation
    def prepare(self):
        """Fixed cost of every candidate (everything except other refs); keep the best K per ref."""
        for i, it in enumerate(self.items):
            scored = []
            for static_cost, r, key, label in self.candidates(it):
                hs = self.hard_hits(it, r, i, stop_at_one=False)  # no refs placed yet -> static only
                scored.append((HARD * hs + static_cost + self.soft_cost(it, r, i), r, key, label))
            scored.sort(key=lambda c: c[0])
            it.cands = scored[:CANDS_KEPT]

    def ref_conflicts(self, i, r):
        """Other refs on this spot: 1 per ref the text overlaps, REF_NEAR per ref only inside TEXT_CLEAR.
        Counts refs being placed and refs left in place (only_fix)."""
        it = self.items[i]
        n = 0.0
        others = [self.items[k].rect for k in self.texts[it.side].query(r, TEXT_CLEAR + 0.01) if k != i]
        others += [self.fixed[it.side][k] for k in self.fixed_grid[it.side].query(r, TEXT_CLEAR + 0.01)]
        for o in others:
            if not (r[2] + TEXT_CLEAR <= o[0] or o[2] + TEXT_CLEAR <= r[0] or r[3] + TEXT_CLEAR <= o[1] or o[3] + TEXT_CLEAR <= r[1]):
                n += 1.0 if rect_overlap_area(r, o) > 0 else REF_NEAR
        return n

    def _put(self, i, ci):
        it = self.items[i]
        if it.rect is not None:
            self.texts[it.side].remove(i, it.rect)
        it.ci = ci
        it.cost, it.rect, it.angle, it.label = it.cands[ci]
        self.texts[it.side].add(i, it.rect)

    def anneal(self, seed=1):
        import random
        rnd = random.Random(seed)
        n = len(self.items)
        if not n:
            return
        P = HARD * self.HARD_WEIGHT["ref"]
        for i in range(n):
            self._put(i, 0)
        iters = SA_ITERS_PER_REF * n
        t0, t1 = SA_T_START, SA_T_END
        conflicted = [i for i in range(n) if self.ref_conflicts(i, self.items[i].rect)]
        for step in range(iters):
            T = t0 * (t1 / t0) ** (step / iters)
            if conflicted and rnd.random() < 0.6:
                i = conflicted[rnd.randrange(len(conflicted))]
            else:
                i = rnd.randrange(n)
            it = self.items[i]
            K = len(it.cands)
            if K < 2:
                continue
            cj = int(K * rnd.random() ** 2)
            if cj == it.ci:
                continue
            new = it.cands[cj]
            c_old = self.ref_conflicts(i, it.rect)
            c_new = self.ref_conflicts(i, new[1])
            delta = new[0] - it.cost + P * (c_new - c_old)
            if delta <= 0 or rnd.random() < math.exp(-delta / T):
                self._put(i, cj)
            if step % 500 == 0:
                conflicted = [k for k in range(n) if self.ref_conflicts(k, self.items[k].rect)]
        self.polish()

    def energy(self):
        P = HARD * self.HARD_WEIGHT["ref"]
        return (sum(it.cost for it in self.items)
                + P * sum(self.ref_conflicts(i, it.rect) for i, it in enumerate(self.items)) / 2.0)

    def polish(self):
        """Zero-temperature passes: each ref takes its best spot given all the others."""
        P = HARD * self.HARD_WEIGHT["ref"]
        for _ in range(PASSES):
            moved = 0
            for i, it in enumerate(self.items):
                cur = it.cost + P * self.ref_conflicts(i, it.rect)
                best, bj = cur, it.ci
                for cj, c in enumerate(it.cands):
                    if c[0] >= best:
                        break
                    v = c[0] + P * self.ref_conflicts(i, c[1])
                    if v < best - 1e-9:
                        best, bj = v, cj
                if bj != it.ci:
                    self._put(i, bj)
                    moved += 1
            if not moved:
                break

    # -------------------------------------------------- run
    def freeze_clean(self):
        """only_fix mode: refs that actually overlap something (touch a pad, silk, the board edge or
        another ref, or sit under another part) get moved; all others stay put. Near misses stay."""
        for i, it in enumerate(self.items):
            it.rect = text_rect(it.text)
            self.texts[it.side].add(i, it.rect)
        keep, still = [], []
        for i, it in enumerate(self.items):
            if self.touching(it, it.rect, i) or self.under_parts(it, it.rect) or self.untidy(it):
                r = it.rect
                # its current spot stays a candidate, so a moved ref never ends up worse off
                it.stay = ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2,
                           round(it.text.GetTextAngleDegrees() % 180.0, 1), round(mm(it.text.GetTextHeight()), 3))
                keep.append(it)
            else:
                still.append(it)
        # refs that stay put still count as refs (same weights), not as generic obstacles
        for it in still:
            self.fixed[it.side].append(it.rect)
            self.fixed_grid[it.side].add(len(self.fixed[it.side]) - 1, it.rect)
        self.items = keep
        self.texts = {"F": Grid(), "B": Grid()}
        self.frozen = len(still)

    def untidy(self, it):
        """Still the footprint's default ref (1.2 mm, left/bottom justified, e.g. after a footprint swap
        or a reset), or a stroke KiCad will cap: treat as needing a move/fix."""
        t = it.text
        h = mm(t.GetTextHeight())
        default = abs(h - DEFAULT_REF_H) < 0.01 and (t.GetHorizJustify() != pcbnew.GR_TEXT_H_ALIGN_CENTER
                                                     or t.GetVertJustify() != pcbnew.GR_TEXT_V_ALIGN_CENTER)
        return default or mm(t.GetTextThickness()) > STROKE_MAX * h + 1e-6

    def touching(self, it, r, me):
        """True if the text really overlaps a pad, silk, another ref, or crosses the board edge."""
        if self.edge_polys and not any(pt_in_poly((r[0] + r[2]) / 2, (r[1] + r[3]) / 2, p) for p in self.edge_polys):
            return True
        for k in self.static[it.side].query(r, 0.01):
            o = self.static_obs[it.side][k]
            if o.kind == "silk" and o.owner is not None and o.owner is it.fp:
                continue   # touching its own outline is accepted
            if o.kind in ("pad", "silk", "text", "edge") and o.hits(r, 0.0):
                return True
        for k in self.texts[it.side].query(r, 0.01):
            if k != me and rect_overlap_area(r, self.items[k].rect) > 0:
                return True
        return False

    def run(self):
        self.collect()
        self.frozen = 0
        if self.only_fix:
            self.freeze_clean()
        self.measure()
        for it in self.items:
            it.rect = None
        self.prepare()
        best = None
        for seed in range(1, SA_SEEDS + 1):   # a few independent searches, keep the best layout
            self.texts = {"F": Grid(), "B": Grid()}
            for it in self.items:
                it.rect = None
            self.anneal(seed)
            e = self.energy()
            if best is None or e < best[0]:
                best = (e, [it.ci for it in self.items])
        if self.only_fix and self.items:   # never worse than leaving every ref where it is
            stay = [next((j for j, c in enumerate(it.cands) if c[3] == "stay"), None) for it in self.items]
            if None not in stay:
                self.texts = {"F": Grid(), "B": Grid()}
                for it in self.items:
                    it.rect = None
                for i, ci in enumerate(stay):
                    self._put(i, ci)
                e = self.energy()
                if e <= best[0]:
                    best = (e, stay)
        self.texts = {"F": Grid(), "B": Grid()}
        for it in self.items:
            it.rect = None
        for i, ci in enumerate(best[1]):
            self._put(i, ci)
        self.apply()
        return self.report()

    def apply(self):
        for i, it in enumerate(self.items):
            w, h, off, tw, th = it.dims[it.angle]
            cx, cy = (it.rect[0] + it.rect[2]) / 2, (it.rect[1] + it.rect[3]) / 2
            t = it.text
            t.SetTextSize(pcbnew.VECTOR2I(tw, th))
            t.SetTextThickness(iu(self.stroke_for(mm(th), mm(t.GetTextThickness()))))
            t.SetTextAngle(pcbnew.EDA_ANGLE(it.angle[0], pcbnew.DEGREES_T))
            t.SetPosition(pcbnew.VECTOR2I(iu(cx - off[0]), iu(cy - off[1])))
        # status from the final layout (a late fallback can land on a ref placed earlier)
        for i, it in enumerate(self.items):
            hh = self.hard_hits(it, it.rect, i, stop_at_one=False)
            if "own_silk" in getattr(self, "last_kinds", ()):   # touching its own outline is fine
                hh -= self.HARD_WEIGHT["own_silk"]
            if hh > 1e-9:
                it.status = "COLLIDES"
            elif self.under_parts(it, it.rect):
                it.status = "under another part"
            elif it.label == "inside":
                it.status = "inside own outline"
            else:
                it.status = "ok"

    def stroke_for(self, h, cur):
        """Stroke for text of height h: at least STROKE (and the board's min), at most what KiCad
        draws (STROKE_MAX x height). A typed stroke above that cap (e.g. 1 mm on 0.5 mm text) is fixed."""
        want = max(STROKE, self.board_min_thick, min(cur, STROKE_MAX * h))
        cap = STROKE_MAX * h
        if want > cap + 1e-9:
            self.short_stroke = getattr(self, "short_stroke", 0) + 1
            return round(cap, 4)
        return round(want, 4)

    def report(self):
        bad = [it for it in self.items if it.status != "ok"]
        shrunk = [it for it in self.items if abs(it.angle[1] - it.size0) > 1e-6]
        lines = ["silk_cleanup: %d refs placed, %d clean, %d need a look, %d shrunk" % (len(self.items), len(self.items) - len(bad), len(bad), len(shrunk))]
        if self.only_fix:
            lines.append("  (%d refs were already clean and stayed where they were)" % self.frozen)
        for n in self.notes:
            lines.append("  note: " + n)
        if getattr(self, "short_stroke", 0):
            lines.append("  note: %d refs are too small for a %.2f mm stroke (KiCad caps it at %d%% of the height): use >= %.2f mm text"
                         % (self.short_stroke, STROKE, round(STROKE_MAX * 100), STROKE / STROKE_MAX))
        for it in sorted(bad, key=lambda x: (x.status, x.fp.GetReference())):
            lines.append("  %-8s %s  (%s side, at %.2f, %.2f)" % (it.fp.GetReference(), it.status, it.side,
                                                                 (it.rect[0] + it.rect[2]) / 2, (it.rect[1] + it.rect[3]) / 2))
        return lines, bad


def _fields(fp):
    try:
        return list(fp.GetFields())
    except Exception:
        return [fp.Value()]


def _takes_layer(via):
    try:
        via.GetWidth(pcbnew.F_Cu)
        return True
    except TypeError:
        return False


# ---------------------------------------------------------------- field visibility audit
class FieldFix:
    """One suggested change so that only the ref shows on silk.
    kind: 'hide' (non-ref field visible on silk), 'to_silk' (ref on another layer), 'show' (ref hidden)."""
    __slots__ = ("fp", "field", "kind", "default", "label")

    def __init__(self, fp, field, kind, default, label):
        self.fp, self.field, self.kind, self.default, self.label = fp, field, kind, default, label

    def apply(self):
        f = self.field
        if self.kind == "hide":
            f.SetVisible(False)
        elif self.kind == "to_silk":
            back = self.fp.GetLayer() == pcbnew.B_Cu
            f.SetLayer(pcbnew.B_SilkS if back else pcbnew.F_SilkS)
            f.SetMirrored(back)
            f.SetVisible(True)
            f.SetTextThickness(max(f.GetTextThickness(), iu(0.15)))   # Fab text is often thinner than silk allows
        elif self.kind == "show":
            f.SetVisible(True)


def field_fixes(board):
    """Footprints showing more than their ref on silk, or whose ref is not on silk.
    Footprint artwork text (e.g. '-12V' on the Euro header, '+' on caps) is PCB_TEXT, not a field,
    so it is never listed or changed."""
    silk = (pcbnew.F_SilkS, pcbnew.B_SilkS)
    out = []
    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        ref = fp.Reference()
        name = fp.GetReference()
        layer = board.GetLayerName(ref.GetLayer())
        if ref.GetLayer() not in silk:
            out.append(FieldFix(fp, ref, "to_silk", True,
                                "%-7s Reference is on %s -> move to silk" % (name, layer)))
        elif not ref.IsVisible():
            out.append(FieldFix(fp, ref, "show", False,
                                "%-7s Reference is hidden -> show (net ties/logos: usually leave)" % name))
        for f in fp.GetFields():
            if f.IsReference() or not f.IsVisible() or f.GetLayer() not in silk:
                continue
            txt = f.GetShownText(False)
            out.append(FieldFix(fp, f, "hide", True, "%-7s %s '%s' shows on %s -> hide" % (
                name, f.GetName(), txt if len(txt) <= 40 else txt[:37] + "...", board.GetLayerName(f.GetLayer()))))
    return out


# ---------------------------------------------------------------- minimal-diff save
def _blocks(text, head):
    """{uuid: (start, end)} of every s-expression block starting with `head`."""
    import re
    out = {}
    i = 0
    while True:
        i = text.find(head, i)
        if i < 0:
            return out
        depth, j = 0, i
        while True:
            c = text[j]
            if c == '"':
                j = text.index('"', j + 1)
                while text[j - 1] == "\\":
                    j = text.index('"', j + 1)
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        m = re.search(r'\(uuid "([^"]+)"\)', text[i:j + 1])
        if m:
            out[m.group(1)] = (i, j + 1)
        i = j + 1


def save_minimal(board, src_path, out_path, tmp_path):
    """Save only the footprint fields we changed: pcbnew writes the whole board to tmp_path,
    then each changed (property ...) block is copied into the original text by uuid.
    Keeps the rest of the file byte-identical (a plain Save drops e.g. ki_fp_filters)."""
    board.Save(tmp_path)
    new = open(tmp_path, encoding="utf-8").read()
    old = open(src_path, encoding="utf-8").read()
    nb = _blocks(new, '(property "')
    ob = _blocks(old, '(property "')
    edits = []
    for u, (a, b) in ob.items():
        if u in nb:
            na, nbb = nb[u]
            if old[a:b] != new[na:nbb]:
                edits.append((a, b, new[na:nbb]))
    missing = [u for u in ob if u not in nb]
    for a, b, rep_ in sorted(edits, reverse=True):
        old = old[:a] + rep_ + old[b:]
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(old)
    return len(edits), missing


# ---------------------------------------------------------------- CLI
def main(argv=None):
    import argparse
    import os
    import shutil
    import time
    ap = argparse.ArgumentParser(description="Place silkscreen refs next to their parts (board must be closed in KiCad).")
    ap.add_argument("board")
    ap.add_argument("-o", "--output")
    ap.add_argument("--in-place", action="store_true", help="overwrite the board (a .bak-<date> copy is made first)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--side", choices=["F", "B"])
    ap.add_argument("--refs", help="comma-separated refs to move (others stay put)")
    ap.add_argument("--keep-angle", action="store_true", help="keep each ref's current 0/90 orientation")
    ap.add_argument("--size", type=float, help="set every moved ref to this text height, mm")
    ap.add_argument("--large-size", type=float, help="text height for panel parts (footprints with a Panel Type/Name field: jacks, pots, sliders, buttons), mm")
    ap.add_argument("--drc", action="store_true", help="after saving, run kicad-cli DRC on the output and print the silk/text counts")
    ap.add_argument("--min-size", type=float, help="let crowded refs shrink down to this height, mm (never under the board's min text height)")
    ap.add_argument("--full-save", action="store_true", help="plain pcbnew save of the whole board (default: only changed field blocks)")
    ap.add_argument("--under", choices=sorted(UNDER_LEVELS), default="prefer-not",
                    help="refs under other parts' bodies: avoid | prefer-not (default) | allow")
    ap.add_argument("--only-fix", action="store_true", help="only move refs that touch a pad/silk/edge/another ref or sit under another part")
    ap.add_argument("--list-fields", action="store_true", help="list fields other than the ref showing on silk (and refs not on silk), then exit")
    ap.add_argument("--fix-fields", help="'default' = apply the suggested fixes that are on by default, or REF[:FIELD],... "
                                         "(e.g. J209:Value,J210:Reference)")
    a = ap.parse_args(argv)
    if not (a.output or a.in_place or a.dry_run or a.list_fields):
        ap.error("give -o OUT, --in-place or --dry-run")
    board = pcbnew.LoadBoard(a.board)
    fixes = field_fixes(board)
    if a.list_fields:
        for fx in fixes:
            print("[%s] %s" % ("x" if fx.default else " ", fx.label))
        return
    if a.fix_fields:
        if a.fix_fields == "default":
            chosen = [fx for fx in fixes if fx.default]
        else:
            want = [w.split(":") for w in a.fix_fields.split(",")]
            chosen = [fx for fx in fixes for w in want
                      if fx.fp.GetReference() == w[0] and (len(w) == 1 or fx.field.GetName() == w[1])]
        for fx in chosen:
            fx.apply()
            print("field fix:", fx.label)
    t0 = time.time()
    placer = SilkCleanup(board, refs=a.refs.split(",") if a.refs else None, side=a.side, keep_angle=a.keep_angle,
                            size=a.size, min_size=a.min_size, under=a.under,
                            only_fix=a.only_fix, large_size=a.large_size)
    lines, _ = placer.run()
    print("\n".join(lines))
    print("  (%.1f s)" % (time.time() - t0))
    if a.dry_run:
        return
    out = a.output or a.board
    if a.in_place:
        bak = "%s.bak-%s_pre-silk-cleanup" % (a.board, time.strftime("%Y-%m-%d"))
        shutil.copy2(a.board, bak)
        print("backup:", bak)
    if a.full_save:
        board.Save(out)
    else:
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".kicad_pcb")
        os.close(fd)
        try:
            n, missing = save_minimal(board, a.board, out, tmp)
        finally:
            os.remove(tmp)
        print("changed %d field blocks%s" % (n, (" (%d fields pcbnew drops on save, e.g. ki_fp_filters, kept as they were)"
                                                  % len(missing)) if missing else ""))
    print("saved:", os.path.abspath(out))
    if a.drc:
        print("\n".join(drc_silk_summary(out)))


def drc_silk_summary(path):
    """kicad-cli DRC on a temp copy (with the project's rules): silk/text counts, refs split out.
    Dan's suggestion 2026-11-30: check the result with the real DRC, not only the script's own model."""
    import json, os, shutil, subprocess, tempfile
    from collections import Counter
    tmp = tempfile.mkdtemp()
    stem = os.path.splitext(os.path.basename(path))[0]
    d = os.path.dirname(os.path.abspath(path))
    shutil.copy(path, os.path.join(tmp, "b.kicad_pcb"))
    pros = [f for f in os.listdir(d) if f.endswith((".kicad_pro", ".kicad_dru"))]
    for ext in (".kicad_pro", ".kicad_dru"):
        src = next((os.path.join(d, f) for f in pros if f == stem + ext), None) or next((os.path.join(d, f) for f in pros if f.endswith(ext)), None)
        if src:
            shutil.copy(src, os.path.join(tmp, "b" + ext))
    rpt = os.path.join(tmp, "drc.json")
    subprocess.run(["kicad-cli", "pcb", "drc", "--format", "json", "--severity-all", "-o", rpt, os.path.join(tmp, "b.kicad_pcb")], capture_output=True)
    if not os.path.exists(rpt):
        return ["drc: kicad-cli failed"]
    c = Counter()
    refs_on_pads = []
    for v in json.load(open(rpt))["violations"]:
        t = v["type"]
        if not (t.startswith("silk") or t.startswith("text")):
            continue
        descs = [i["description"] for i in v["items"]]
        refy = any("Reference field" in x for x in descs)
        c["%s (%s)" % (t, "refs" if refy else "outlines/art")] += 1
        if refy and t == "silk_over_copper":
            refs_on_pads.append(" | ".join(descs))
    shutil.rmtree(tmp, ignore_errors=True)
    out = ["DRC (kicad-cli) silk/text: " + (", ".join("%s %d" % kv for kv in sorted(c.items())) or "none")]
    out += ["  ref on copper/pad: " + x for x in refs_on_pads]
    return out


if __name__ == "__main__":
    main()
