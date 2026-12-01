"""STEP (ISO 10303-21, AP214) written from scratch, and KiCad's embedded-file wrapping for it.

Solids only: boxes and other flat-faced blocks for the die, its attach layer and its pads, and each wire as a chain of
exact cylinders. Every solid is named and coloured. A die with artwork has its top face split into two colours, each
face coloured on its own: STEP has no pictures, but it does have faces. The header says the file was made by Wire Bond
Bench, part of wirebond.svg, as every file the bench writes does. Units are millimetres, z up, as KiCad places a
footprint's model.

    w = writer()
    w.hexa("U1 die", [0.2, 0.22, 0.27], corners)       # eight corners, bottom four then top four, anticlockwise
    w.tube("W01", rgb, path, 0.025)                      # a wire, as cylinders along a path of points
    text = w.text("U1")                                  # the whole file
    out = outlines(mask, w, h)                           # a two-colour picture as loops, for w.painted()
    e = embed("bond.step", text); file_entry(e, "model", "\\t\\t")   # KiCad's embedded file

The text is byte for byte what app/js/step.js writes for the same calls, numbers included.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import base64 as _b64
import hashlib
import math
import re
from itertools import repeat
from operator import mul as _times, sub as _minus

from ._js import Obj, obj, to_fixed, truthy
from .brand import BRAND


def _hypot(*xs):
    "Math.hypot as V8 works it out (scaled by the largest, Kahan-summed squares), so the last bit agrees"
    m, nan = 0.0, False
    for x in xs:
        x = float(x)
        if x != x: nan = True
        elif abs(x) > m: m = abs(x)
    if m == math.inf: return math.inf
    if nan: return math.nan
    if m == 0: return 0.0
    s = comp = 0.0
    for x in xs:
        n = abs(float(x)) / m
        summand = n * n - comp
        pre = s + summand
        comp = (pre - s) - summand
        s = pre
    return math.sqrt(s) * m


# A STEP real always has a decimal point: 1 is written "1.".
def r(v) -> str:
    s = to_fixed(0 if abs(v) < 5e-10 else +v, 9).rstrip("0")
    return "0." if s == "-0." else s


def _bad(m):
    return "__" if ord(m.group(0)) > 0xFFFF else "_"   # JavaScript sees a character past U+FFFF as two


def str_(s) -> str:
    "a STEP string: quoted, with anything but printable ASCII as _"
    return "'" + re.sub(r"[^\x20-\x7e]", _bad, str(s).replace("\\", "\\\\").replace("'", "''")) + "'"


def sub(a, b): return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
def len_(a): return _hypot(a[0], a[1], a[2])


def unit(a):
    L = len_(a)
    if not truthy(L): L = 1
    return [a[0] / L, a[1] / L, a[2] / L]


def cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
def dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
def perp(t): return unit(cross(t, [0, 0, 1] if abs(t[2]) < 0.9 else [1, 0, 0]))


Q = "''"   # STEP's empty string, for the nested f-strings below


def _oe(add, e, f): return add(f"ORIENTED_EDGE('',*,*,{e},{'.T.' if f else '.F.'})")


# Eight corners, bottom four then top four, each four anticlockwise seen from above.
BOX_FACES = [[0, 3, 2, 1], [4, 5, 6, 7], [0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6], [3, 0, 4, 7]]


class Writer:
    "what writer() gives: block, hexa, cylinder, tube, painted and text, as step.js's writer does, and solids, a count"

    def __init__(self):
        self.lines, self.dirs, self.styles, self._solids, self.styled = [], {}, {}, [], []
        self.n = 0

    @property
    def solids(self): return len(self._solids)

    def add(self, s):
        self.n += 1
        self.lines.append(f"#{self.n}={s};")
        return "#" + str(self.n)

    def pt(self, p): return self.add(f"CARTESIAN_POINT('',({','.join(map(r, p))}))")

    def dir(self, d):
        d = unit(d)
        k = ",".join(map(r, d))
        if k not in self.dirs: self.dirs[k] = self.add(f"DIRECTION('',({k}))")
        return self.dirs[k]

    def axis(self, p, z, x): return self.add(f"AXIS2_PLACEMENT_3D('',{self.pt(p)},{self.dir(z)},{self.dir(x)})")
    def vertex(self, p): return self.add(f"VERTEX_POINT('',{self.pt(p)})")

    def style(self, rgb):
        add = self.add
        k = ",".join(to_fixed(+v, 3) for v in rgb)
        if k not in self.styles:
            c = add(f"COLOUR_RGB('',{k})")
            fill = add(f"FILL_AREA_STYLE('',({add(f'FILL_AREA_STYLE_COLOUR({Q},{c})')}))")
            side = add(f"SURFACE_SIDE_STYLE('',({add(f'SURFACE_STYLE_FILL_AREA({fill})')}))")
            self.styles[k] = add(f"PRESENTATION_STYLE_ASSIGNMENT(({add(f'SURFACE_STYLE_USAGE(.BOTH.,{side})')}))")
        return self.styles[k]

    def solid(self, name, rgb, faces):
        add = self.add
        shell = add(f"CLOSED_SHELL('',({','.join(faces)}))")
        id = add(f"MANIFOLD_SOLID_BREP({str_(name)},{shell})")
        self._solids.append(id)
        self.styled.append(add(f"STYLED_ITEM('color',({self.style(rgb)}),{id})"))
        return id

    def block(self, name, rgb, verts, faces):
        "A solid with flat faces: corner points, and each face as corner indices running anticlockwise seen from outside."
        add, pt, dir = self.add, self.pt, self.dir
        vx = [self.vertex(p) for p in verts]
        edges = {}

        def edge(a, b):
            k = f"{a}_{b}" if a < b else f"{b}_{a}"
            if k not in edges:
                i, j = (a, b) if a < b else (b, a)
                d = sub(verts[j], verts[i])
                p0 = pt(verts[i])
                line = add(f"LINE('',{p0},{add(f'VECTOR({Q},{dir(d)},{r(len_(d))})')})")
                edges[k] = (i, add(f"EDGE_CURVE('',{vx[i]},{vx[j]},{line},.T.)"))
            i, id = edges[k]
            return add(f"ORIENTED_EDGE('',*,*,{id},{'.T.' if i == a else '.F.'})")

        fs = []
        for f in faces:
            loop = add(f"EDGE_LOOP('',({','.join([edge(a, f[(k + 1) % len(f)]) for k, a in enumerate(f)])}))")
            # Newell's normal, so a face that is a little out of square still faces the right way
            nrm = [0, 0, 0]
            for k, a in enumerate(f):
                p, q = verts[a], verts[f[(k + 1) % len(f)]]
                nrm = [nrm[0] + (p[1] - q[1]) * (p[2] + q[2]), nrm[1] + (p[2] - q[2]) * (p[0] + q[0]), nrm[2] + (p[0] - q[0]) * (p[1] + q[1])]
            plane = add(f"PLANE('',{self.axis(verts[f[0]], nrm, sub(verts[f[1]], verts[f[0]]))})")
            fs.append(add(f"ADVANCED_FACE('',({add(f'FACE_OUTER_BOUND({Q},{loop},.T.)')}),{plane},.T.)"))
        return self.solid(name, rgb, fs)

    def hexa(self, name, rgb, corners): return self.block(name, rgb, corners, BOX_FACES)

    def cylinder(self, name, rgb, a, b, R):
        "An exact cylinder from a to b: one curved face with a seam, and two flat ends."
        add = self.add
        t, L = unit(sub(b, a)), len_(sub(b, a))
        s = perp(t)
        pa, pb = self.axis(a, t, s), self.axis(b, t, s)
        at = lambda p: [p[0] + R * s[0], p[1] + R * s[1], p[2] + R * s[2]]
        v0, v1 = self.vertex(at(a)), self.vertex(at(b))
        c0 = add(f"EDGE_CURVE('',{v0},{v0},{add(f'CIRCLE({Q},{pa},{r(R)})')},.T.)")
        c1 = add(f"EDGE_CURVE('',{v1},{v1},{add(f'CIRCLE({Q},{pb},{r(R)})')},.T.)")
        p0 = self.pt(at(a))
        line = add(f"LINE('',{p0},{add(f'VECTOR({Q},{self.dir(t)},{r(L)})')})")
        seam = add(f"EDGE_CURVE('',{v0},{v1},{line},.T.)")
        oe = lambda e, f: _oe(add, e, f)

        def face(loop, surf, sense):
            el = add(f"EDGE_LOOP('',({','.join(loop)}))")
            return add(f"ADVANCED_FACE('',({add(f'FACE_OUTER_BOUND({Q},{el},.T.)')}),{surf},{sense})")

        loop = [oe(c0, 1), oe(seam, 1), oe(c1, 0), oe(seam, 0)]
        side = face(loop, add(f"CYLINDRICAL_SURFACE('',{pa},{r(R)})"), ".T.")
        loop = [oe(c0, 0)]
        bottom = face(loop, add(f"PLANE('',{pa})"), ".F.")
        loop = [oe(c1, 1)]
        top = face(loop, add(f"PLANE('',{pb})"), ".T.")
        return self.solid(name, rgb, [side, bottom, top])

    def tube(self, name, rgb, pts, d):
        """A wire as a tube along a path of points. The path is thinned to what the tube's own size can show, and each
        cylinder runs a little past a bend, so the outside of the bend has no notch."""
        R = d / 2
        keep = thin(pts, max(0.3 * R, 0.0005))
        if len(keep) < 2: return 0
        for i in range(len(keep) - 1):
            a, b = keep[i], keep[i + 1]
            t, L = unit(sub(b, a)), len_(sub(b, a))
            if L < 1e-7: continue

            def reach(j):
                if j <= 0 or j >= len(keep) - 1: return 0
                u, w = unit(sub(keep[j], keep[j - 1])), unit(sub(keep[j + 1], keep[j]))
                th = math.acos(max(-1, min(1, dot(u, w))))
                return min(R * math.tan(th / 2), 0.45 * L)

            ea, eb = reach(i), reach(i + 1)
            a = [a[0] - t[0] * ea, a[1] - t[1] * ea, a[2] - t[2] * ea]
            b = [b[0] + t[0] * eb, b[1] + t[1] * eb, b[2] + t[2] * eb]
            self.cylinder(name, rgb, a, b, R)
        return len(keep) - 1

    def painted(self, name, base, accent, quad, z0, z1, loops, faces):
        """A block on a four-cornered outline, from z0 to z1, whose top face is split into two colours. Each loop is an
        outline between the two: an accent area's own outline runs anticlockwise seen from above, a hole in one clockwise.
        Every loop has accent on one side and base on the other, so the faces either side of it share its edges and the
        solid stays closed. faces says which loops bound which face: accent [{outer, holes}], base [{outer, holes}], and
        the holes in the base face that reaches the block's edge (edgeHoles)."""
        add, pt, dir, vertex = self.add, self.pt, self.dir, self.vertex
        oe = lambda e, f: _oe(add, e, f)

        def line_edge(va, vb, a, b):
            p0 = pt(a)
            line = add(f"LINE('',{p0},{add(f'VECTOR({Q},{dir(sub(b, a))},{r(len_(sub(b, a)))})')})")
            return add(f"EDGE_CURVE('',{va},{vb},{line},.T.)")

        def bound(es, outer):
            el = add(f"EDGE_LOOP('',({','.join(es)}))")
            return add(f"{'FACE_OUTER_BOUND' if outer else 'FACE_BOUND'}('',{el},.T.)")

        at = lambda p, z: [p[0], p[1], z]
        vb = [vertex(at(p, z0)) for p in quad]
        vt = [vertex(at(p, z1)) for p in quad]
        eb = [line_edge(vb[i], vb[(i + 1) % 4], at(p, z0), at(quad[(i + 1) % 4], z0)) for i, p in enumerate(quad)]
        et = [line_edge(vt[i], vt[(i + 1) % 4], at(p, z1), at(quad[(i + 1) % 4], z1)) for i, p in enumerate(quad)]
        ev = [line_edge(vb[i], vt[i], at(p, z0), at(p, z1)) for i, p in enumerate(quad)]
        all_, painted = [], []
        b0 = bound([oe(e, 0) for e in eb][::-1], True)
        all_.append(add(f"ADVANCED_FACE('',({b0}),{add(f'PLANE({Q},{self.axis([0, 0, z0], [0, 0, -1], [1, 0, 0])})')},.T.)"))
        for i in range(4):
            j = (i + 1) % 4
            d = sub(at(quad[j], 0), at(quad[i], 0))
            bi = bound([oe(eb[i], 1), oe(ev[j], 1), oe(et[i], 0), oe(ev[i], 0)], True)
            all_.append(add(f"ADVANCED_FACE('',({bi}),{add(f'PLANE({Q},{self.axis(at(quad[i], z0), [d[1], -d[0], 0], d)})')},.T.)"))
        # each outline's edges, made once and used by the face on either side
        LE = []
        for L in loops:
            vs, n = [vertex(at(p, z1)) for p in L], len(L)
            LE.append([line_edge(vs[i], vs[(i + 1) % n], at(p, z1), at(L[(i + 1) % n], z1)) for i, p in enumerate(L)])
        fwd = lambda i: [oe(e, 1) for e in LE[i]]
        rev = lambda i: [oe(e, 0) for e in LE[i]][::-1]
        top = add(f"PLANE('',{self.axis([0, 0, z1], [0, 0, 1], [1, 0, 0])})")

        def face(bounds, rgb):
            f = add(f"ADVANCED_FACE('',({','.join(bounds)}),{top},.T.)")
            all_.append(f)
            painted.append((f, rgb))

        face([bound([oe(e, 1) for e in et], True), *[bound(rev(i), False) for i in faces["edgeHoles"]]], base)
        for f in faces["base"]: face([bound(rev(f["outer"]), True), *[bound(rev(i), False) for i in f["holes"]]], base)
        for f in faces["accent"]: face([bound(fwd(f["outer"]), True), *[bound(fwd(i), False) for i in f["holes"]]], accent)
        id = self.solid(name, base, all_)
        for f, rgb in painted: self.styled.append(add(f"STYLED_ITEM('color',({self.style(rgb)}),{f})"))
        return id

    def text(self, name):
        "the whole file, with name as the product's"
        ctx = "#" + str(self.n + 1)
        # Fixed entities, numbered after the geometry, which refers to nothing here
        n = self.n
        put = self.add
        put(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#{n + 5})) GLOBAL_UNIT_ASSIGNED_CONTEXT((#{n + 2},#{n + 3},#{n + 4})) REPRESENTATION_CONTEXT('',''))")
        mm = put("(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.))")
        put("(NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.))")
        put("(NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT())")
        put(f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-07),{mm},'distance_accuracy_value','confusion accuracy')")
        app = put("APPLICATION_CONTEXT('core data for automotive mechanical design processes')")
        put(f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,{app})")
        pc = put(f"PRODUCT_CONTEXT('',{app},'mechanical')")
        prod = put(f"PRODUCT({str_(name)},{str_(name)},'',({pc}))")
        put(f"PRODUCT_RELATED_PRODUCT_CATEGORY('part',$,({prod}))")
        pdf = put(f"PRODUCT_DEFINITION_FORMATION('','',{prod})")
        pdc = put(f"PRODUCT_DEFINITION_CONTEXT('part definition',{app},'design')")
        pd = put(f"PRODUCT_DEFINITION('design','',{pdf},{pdc})")
        pds = put(f"PRODUCT_DEFINITION_SHAPE('','',{pd})")
        origin = self.axis([0, 0, 0], [0, 0, 1], [1, 0, 0])
        rep = put(f"ADVANCED_BREP_SHAPE_REPRESENTATION({str_(name)},({','.join([origin, *self._solids])}),{ctx})")
        put(f"SHAPE_DEFINITION_REPRESENTATION({pds},{rep})")
        put(f"MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',({','.join(self.styled)}),{ctx})")
        BR = BRAND
        lines = "\n".join(self.lines)
        return (f"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('Wire bond assembly',{str_(BR.credit)}),'2;1');\n"
                f"FILE_NAME({str_(str(name) + '.step')},'2026-01-01T00:00:00',(''),(''),{str_(BR.app + ' (' + BR.name + ')')},{str_(BR.app)},{str_(BR.url)});\n"
                f"FILE_SCHEMA(('AUTOMOTIVE_DESIGN {{ 1 0 10303 214 1 1 1 1 }}'));\nENDSEC;\nDATA;\n{lines}\nENDSEC;\nEND-ISO-10303-21;\n")


def writer() -> Writer:
    "a new STEP: add solids to it, then text(name) for the file"
    return Writer()


def thin(pts, tol, most=None):
    """Douglas-Peucker: the fewest points that stay within tol of the path. With most, None as soon as it would keep
    more points than that (step.js has no most: it is for outlines' maxVerts)."""
    if len(pts) < 3: return list(pts) if most is None or len(pts) <= most else None
    keep = bytearray(len(pts))
    keep[0] = keep[len(pts) - 1] = 1
    kept = 2
    if most is not None and kept > most: return None
    # Whole pixel corners in the plane, as an outline's are, take a short cut that gives the same bits: there the cross
    # product is (0, 0, c) with c a whole number, its length exactly |c|, and so each distance |c| / L. The farthest point
    # is then the first with the largest |c|, as the loop below finds it. c = v - K, with v = bx·y - by·x for each point,
    # so the largest |c| is at the largest or the smallest v. Python is too slow to call Math.hypot's port for every
    # point of a big picture's outlines: three minutes, for a 1024-pixel picture of fine detail, against a few seconds.
    flat = all(type(p[0]) is int and type(p[1]) is int and p[2] == 0 for p in pts)
    if flat: xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        a = pts[i]
        ab = sub(pts[j], a)
        L = len_(ab)
        far, k = -1, 0
        if flat and truthy(L) and j - i > 1:
            bx, by = ab[0], ab[1]
            v = list(map(_minus, map(_times, repeat(bx), ys[i + 1:j]), map(_times, repeat(by), xs[i + 1:j])))
            K, hi, lo = bx * ys[i] - by * xs[i], max(v), min(v)
            c = max(hi - K, K - lo)
            at = [v.index(e) for e in (K + c, K - c) if e == hi or e == lo]
            far, k = c / L, i + 1 + min(at)
        else:
            for m in range(i + 1, j):
                am = sub(pts[m], a)
                dd = len_(cross(ab, am)) / L if truthy(L) else len_(am)
                if dd > far: far, k = dd, m
        if far > tol:
            keep[k] = 1
            kept += 1
            if most is not None and kept > most: return None   # it only keeps more from here
            stack.append((i, k))
            stack.append((k, j))
    return [p for i, p in enumerate(pts) if keep[i]]


# ---- a two-colour picture as outlines, for a painted face ----

def _u8(v):
    "a value as Uint8Array.from stores it"
    v = float(v)
    return 0 if v != v or v in (math.inf, -math.inf) else int(v) & 255


def outlines(mask, w, h, opts=None):
    """mask holds 1 for accent and 0 for base, w by h, row 0 at the top. Points are pixel corners [column, row], rows
    counting down as on screen, so an accent area's outline runs clockwise on screen: anticlockwise once y points up, as
    in a model. Returns the loops, which loops bound which face, as painted() takes them, and the number of points:
    {loops, faces: {accent, base, edgeHoles}, verts, w, h}. opts: tol (1.2) and minPx (12).

    opts.maxVerts, which step.js hasn't: outlines with more points than that are no use to the caller, so it stops as soon
    as it is sure there are more, and gives {verts, w, h, over: True}, with verts over maxVerts but not the whole count.
    export.js works every one out, and throws it away."""
    opts = opts or {}
    tol = 1.2 if opts.get("tol") is None else opts.get("tol")
    min_px = 12 if opts.get("minPx") is None else opts.get("minPx")
    most = opts.get("maxVerts")
    m = bytearray(_u8(v) for v in mask)
    N = w * h
    # The edge pixels go to base, so no outline meets the block's edge.
    if N:
        for c in range(w): m[c] = m[(h - 1) * w + c] = 0
        for r_ in range(h): m[r_ * w] = m[r_ * w + w - 1] = 0
    # No two accent pixels may touch only at a corner: there an outline would meet itself. Filling one of the pair joins them.
    changed = True
    while changed:
        changed = False
        for r_ in range(h - 1):
            for i in range(r_ * w, r_ * w + w - 1):
                a, b = m[i], m[i + 1]
                if a != b and a == m[i + w + 1] and b == m[i + w]:
                    m[i + 1 if a else i] = 1
                    changed = True
    comp = [-1] * N

    def label():
        for s in range(N): comp[s] = -1
        n = 0
        for s in range(N):
            if comp[s] >= 0: continue
            v = m[s]
            stack = [s]
            comp[s] = n
            while stack:
                q = stack.pop()
                c = q % w
                if c + 1 < w and comp[q + 1] < 0 and m[q + 1] == v: comp[q + 1] = n; stack.append(q + 1)
                if c > 0 and comp[q - 1] < 0 and m[q - 1] == v: comp[q - 1] = n; stack.append(q - 1)
                if q + w < N and comp[q + w] < 0 and m[q + w] == v: comp[q + w] = n; stack.append(q + w)
                if q >= w and comp[q - w] < 0 and m[q - w] == v: comp[q - w] = n; stack.append(q - w)
            n += 1
        return n

    # Specks smaller than minPx take the colour round them. The base area round the edge never does.
    n = label()
    if min_px > 1:
        size = [0] * n
        for k in range(N): size[comp[k]] += 1
        flipped = False
        for k in range(N):
            if size[comp[k]] < min_px and comp[k] != comp[0]:
                m[k] = (1 - m[k]) & 255
                flipped = True
        if flipped: n = label()
    # Every pixel edge between accent and base, with accent on its left once y points up. With no corner-only touches,
    # each corner starts at most one, so an outline is just followed from corner to corner.
    W1 = w + 1
    nxt = [-1] * (W1 * (h + 1))
    for r_ in range(h):
        for c in range(w):
            i = r_ * w + c
            if not m[i]: continue
            if not m[i + w]: nxt[(r_ + 1) * W1 + c] = (r_ + 1) * W1 + c + 1
            if not m[i + 1]: nxt[(r_ + 1) * W1 + c + 1] = r_ * W1 + c + 1
            if not m[i - w]: nxt[r_ * W1 + c + 1] = r_ * W1 + c
            if not m[i - 1]: nxt[r_ * W1 + c] = (r_ + 1) * W1 + c
    loops, accent, base, edge_holes = [], {}, {}, []
    edge = comp[0] if N else None

    def face_of(mp, k):
        if k not in mp: mp[k] = obj(outer=-1, holes=[])
        return mp[k]

    verts = 0
    for s in range(len(nxt)):
        if nxt[s] < 0: continue
        pts = []
        v = s
        while nxt[v] >= 0:
            pts.append([v % W1, v // W1])
            u = nxt[v]
            nxt[v] = -1
            v = u
        # which accent area and which base area this outline lies between, from the pixels either side of its first edge
        p0, p1 = pts[0], pts[1]
        dc, dr = p1[0] - p0[0], p1[1] - p0[1]
        mc, mr = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2
        ia = math.floor(mr - dc / 2) * w + math.floor(mc + dr / 2)
        ib = math.floor(mr + dc / 2) * w + math.floor(mc - dr / 2)
        area = 0
        for i in range(len(pts)):
            p, q = pts[i], pts[(i + 1) % len(pts)]
            area += p[0] * q[1] - q[0] * p[1]
        own, k, L = area < 0, len(loops), simplify_loop(pts, tol, None if most is None else most - verts)
        if L is None: return obj(verts=most + 1, w=w, h=h, over=True)
        loops.append(L)
        verts += len(L)
        if most is not None and verts > most: return obj(verts=verts, w=w, h=h, over=True)
        A = face_of(accent, comp[ia])
        if own: A.outer = k
        else: A.holes.append(k)
        if comp[ib] == edge: edge_holes.append(k)
        else:
            B = face_of(base, comp[ib])
            if not own: B.outer = k
            else: B.holes.append(k)
    return obj(loops=loops, faces=obj(accent=list(accent.values()), base=list(base.values()), edgeHoles=edge_holes),
               verts=verts, w=w, h=h)


def simplify_loop(L, tol, most=None):
    """A closed outline with its straight runs as single edges, then thinned to within tol. With most, None once it is
    sure to have more points than that (step.js has no most: it is for outlines' maxVerts)."""
    n = len(L)
    P = [p for i, p in enumerate(L)
         if (p[0] - L[(i + n - 1) % n][0]) * (L[(i + 1) % n][1] - p[1]) != (p[1] - L[(i + n - 1) % n][1]) * (L[(i + 1) % n][0] - p[0])]
    if tol <= 0 or len(P) < 6: return P if most is None or len(P) <= most else None
    far, fd = 0, -1
    for i, p in enumerate(P):
        d = (p[0] - P[0][0]) ** 2 + (p[1] - P[0][1]) ** 2
        if d > fd: fd, far = d, i

    def half(pts, m):
        t = thin([[p[0], p[1], 0] for p in pts], tol, m)
        return None if t is None else [[p[0], p[1]] for p in t]

    # Each half loses its last point, so the outline has one point fewer than each half keeps. Were it to fall under 3, P
    # (6 or more) is used, so it's over most then too.
    a = half(P[:far + 1], None if most is None else most + 1)
    if a is None: return None
    b = half(P[far:] + [P[0]], None if most is None else most - len(a) + 2)
    if b is None: return None
    out = a[:-1] + b[:-1]
    return out if len(out) >= 3 else P


# ---- embedding a file in a KiCad board or footprint ----
# KiCad stores an embedded file as a zstd frame, base64 encoded, checked by the lowercase SHA-256 of the file itself.
# A zstd frame may hold its data in uncompressed blocks, so no compressor is needed. KiCad compresses it on its next save.

def _bytes(content) -> bytes:
    "content as bytes: text as UTF-8, a lone surrogate as U+FFFD, as TextEncoder does"
    if isinstance(content, str): return re.sub("[\ud800-\udfff]", "�", content).encode("utf-8")
    return bytes(content)


def zstd_raw(data) -> bytes:
    "data in one zstd frame of uncompressed blocks"
    data = bytes(data)
    BLK = 131072
    n_blocks = max(1, -(-len(data) // BLK))
    out = bytearray(b"\x28\xb5\x2f\xfd\xa0")   # magic; descriptor: single segment, 4-byte content size
    out += (len(data) & 0xFFFFFFFF).to_bytes(4, "little")
    for b in range(n_blocks):
        c = data[b * BLK:(b + 1) * BLK]
        h = (1 if b == n_blocks - 1 else 0) | (len(c) << 3)
        out += bytes([h & 255, (h >> 8) & 255, (h >> 16) & 255])
        out += c
    return bytes(out)


def sha256(data) -> str:
    "the lowercase hex SHA-256 of bytes"
    return hashlib.sha256(bytes(data)).hexdigest()


def base64(data) -> str:
    return _b64.b64encode(bytes(data)).decode("ascii")


def embed(name, content) -> Obj:
    "What KiCad needs to embed a file: its checksum, and its data as base64 lines for the \"(data |...|)\" token."
    data = _bytes(content)
    b64 = base64(zstd_raw(data))
    lines = [b64[i:i + 76] for i in range(0, len(b64), 76)]
    return obj(name=name, checksum=sha256(data), lines=lines, bytes=len(data))


def file_entry(e, type, tab) -> str:
    "The file itself, as KiCad writes it in a board's or a footprint's embedded_files list, at the given indent."
    data = ("\n" + tab + "\t\t").join(e["lines"])
    return (f"{tab}(file\n{tab}\t(name \"{e['name']}\")\n{tab}\t(type {type})\n{tab}\t(data |{data}|)\n"
            f"{tab}\t(checksum \"{e['checksum']}\")\n{tab})")


def file_ref(e, type, tab) -> str:
    "A footprint's reference to a file the board holds."
    return (f"{tab}(embedded_files\n{tab}\t(file\n{tab}\t\t(name \"{e['name']}\")\n{tab}\t\t(type {type})\n"
            f"{tab}\t\t(checksum \"{e['checksum']}\")\n{tab}\t)\n{tab})")
