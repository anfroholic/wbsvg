"""The marriage: place a die on a substrate, pair its pads with lands under different regimes, and measure and check the
wires. Everything is in board millimetres, y down, except loop moves and heights, which are micrometres as in SPEC.md.

    S = session.new_session()             # then a die in S.die, lands in S.lands and S.landBy, as wbsvg.bench loads them
    auto_place(S)                          # S.place: on the paddle, or centred on the lands, at the rotation with least wire
    S.wires = REGIMES["number"]["run"](S)  # or "ring", "nets", "board", "drawn"; "board" and "drawn" have a "needs" too
    measure(S, S.wires)                    # wire count, total and longest length, crossings, nets agreeing
    check(S)                               # { rows, list }: every design rule check, as the bench's Checks tab lists them
    zone_check(S)                          # the checks again with each die at the edges of its placement tolerance zone

A port of app/js/model.js, function for function: the same names in snake_case, the same keys on every object.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import math
import re
from functools import reduce

from . import rules as R
from ._js import Obj, js_round, num, obj, parse_float, parse_int, to_fixed, to_number, truthy

INF = math.inf


# ---- JavaScript's arithmetic, where Python's differs ----

def rot(x, y, d):
    "KiCad's rotation, as rot in app/js/kicad.js (a copy, so this module needs no wbsvg.kicad): (x cos a + y sin a, -x sin a + y cos a)"
    if not truthy(d): return [x, y]
    c, s = math.cos(d * math.pi / 180), math.sin(d * math.pi / 180)
    return [x * c + y * s, -x * s + y * c]


def _hypot2(x, y):
    "Math.hypot(x, y): wbsvg._js.hypot, bit for bit (V8's scaled sum), written out for two numbers, as every call here has two"
    ax, ay = abs(x), abs(y)
    if ax != ax or ay != ay: return INF if ax == INF or ay == INF else math.nan
    m = ax if ax > ay else ay
    if m == INF: return INF
    if m == 0: return 0.0
    n1, n2 = ax / m, ay / m
    return math.sqrt(n1 * n1 + n2 * n2) * m


def _min(xs):
    "Math.min(...xs): Infinity for none, NaN if any is NaN"
    m = INF
    for x in xs:
        if x != x: return math.nan
        if x < m: m = x
    return m


def _max(xs):
    "Math.max(...xs): -Infinity for none, NaN if any is NaN"
    m = -INF
    for x in xs:
        if x != x: return math.nan
        if x > m: m = x
    return m


def _div(a, b):
    "a / b, with JavaScript's answer where b is 0"
    if b == 0:
        if a == 0 or a != a: return math.nan
        return math.copysign(INF, a) * math.copysign(1, b)
    return a / b


def _s(v) -> str:
    "String(v)"
    if v is None: return "null"
    if isinstance(v, str): return v
    if isinstance(v, (bool, int, float)): return num(v)
    return str(v)


def _join(xs, sep=",") -> str:
    "Array.prototype.join: null and undefined join as nothing"
    return sep.join("" if x is None else _s(x) for x in xs)


def _fx(v, d) -> str:
    "(+v).toFixed(d)"
    return to_fixed(to_number(v), d)


def _or0(v):
    return v if truthy(v) else 0


class _Ids:
    "a JavaScript Set of objects: by identity, in the order they were added"
    __slots__ = ("_d",)

    def __init__(self, xs=()):
        self._d = {}
        for x in xs: self.add(x)

    def add(self, x): self._d.setdefault(id(x), x)
    def has(self, x): return id(x) in self._d
    def __len__(self): return len(self._d)
    def __iter__(self): return iter(list(self._d.values()))


def _uniq(a):
    return list(_Ids(a))


def _has(lst, x):
    "Array.prototype.includes for objects"
    return any(y is x for y in lst)


# ---- loops: same moves model as drc.loop ----

def parse_moves(moves, span):
    pts = [[0, 0]]
    x = z = 0
    for m in [t for t in re.split(r"\s+", _s(moves).strip()) if t]:
        parts = m.split("/")
        v = parts[0]
        h = parts[1] if len(parts) > 1 else None
        if h is None or math.isnan(parse_float(v)) or math.isnan(parse_float(h)): return None
        z += parse_float(v)
        x += parse_float(h) / 100 * span if h.endswith("%") else parse_float(h)
        pts.append([x, z])
    return pts


def loop_pts(moves, span, dz):
    p = parse_moves(moves, span) or [[0, 0]]
    p.append([span, dz])
    return p


def z_at(pts, x):
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        if a[0] <= x <= b[0] and b[0] > a[0]: return a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])
    return pts[-1][1]


def smooth(pts, per=None):
    out, P = [], [pts[0], *pts, pts[-1]]
    per = per or 8
    for i in range(1, len(P) - 2):
        a, b, c, d = P[i - 1], P[i], P[i + 1], P[i + 2]
        for s in range(per):
            t = s / per
            out.append([0.5 * (2 * b[j] + (c[j] - a[j]) * t + (2 * a[j] - 5 * b[j] + 4 * c[j] - d[j]) * t * t
                               + (3 * b[j] - a[j] - 3 * c[j] + d[j]) * t * t * t) for j in (0, 1)])
    out.append(pts[-1])
    return out


def loop_curve(type, span, dz):
    "a vertical rise from the first bond stays crisp; the spline starts at the top of it"
    pts = loop_pts(type.moves, span, dz)
    if type.interp == "polyline": return pts
    if len(pts) > 2 and pts[1][0] == 0: return [pts[0], *smooth(pts[1:])]
    return smooth(pts)


# Two types leave the wire and loop to the person at the bonder. This pad goes to this land, and nothing more is said.
# GENERIC is a decision: someone chose to let the bonder pick. UNDEFINED means nobody has said anything, as on a board
# whose wires name no type. Neither has a spec. d 0 and empty moves are there so nothing reads them as one; both draw
# along choice_path, below.
UNDEFINED, UNDEFINED_LABEL = "UNDEFINED", "Undefined: not specified"
GENERIC, GENERIC_LABEL = "GENERIC", "Generic: bonder's choice"
CHOICE_TUBE_UM = 20  # a visible thickness for drawings and 3D models of these wires, never a wire size


def UNDEFINED_TYPE():
    return obj(name=UNDEFINED, bonderChoice=True, family="undefined", style="", material="", d=0, dir="forward", moves="",
               interp="spline", colour="#a9b4b1")


def GENERIC_TYPE():
    return obj(name=GENERIC, bonderChoice=True, generic=True, family="generic", style="", material="", d=0, dir="forward",
               moves="", interp="spline", colour="#d3dbd9")


# Bonder's choice: either of the two. Anything that needs a wire size or a loop asks this, never the names.
def is_bonder_choice(t) -> bool:
    return t is not None and t is not False and t.get("bonderChoice") is True


def is_generic_type(t) -> bool:
    return is_bonder_choice(t) and t.get("generic") is True


def is_undefined_type(t) -> bool:
    return is_bonder_choice(t) and t.get("generic") is not True


def is_bonder_choice_wire(S, w) -> bool:
    return is_bonder_choice(type_of(S, w.type))


def is_undefined_wire(S, w) -> bool:
    return is_undefined_type(type_of(S, w.type))


RESERVED_NAME = re.compile(r"^(undefined|generic)$", re.I)


def type_label(name):
    return UNDEFINED_LABEL if name == UNDEFINED else GENERIC_LABEL if name == GENERIC else name


def choice_path(span, z0, z1, clear=None, n=None):
    """The one path for every bonder's choice wire, generic or undefined: a single shallow arc from end to end, s in um
    along the run, z in um above the board. It is a parabola over the straight line between the two bond heights. Its
    lift is a quarter of the height difference, which levels it off at the higher end, plus at least 4% of the span, and
    more if needed to pass over each [s, zMin] in clear: the die edges it leaves. No vertical rise, flat top or kink, so
    it never passes for a loop, and it bends the same way all along, so it renders clean."""
    n = n or 32
    dz, out = abs(z1 - z0), []
    extra = 0.04 * span
    for s, zMin in clear or []:
        t = _div(s, span)
        b = t * (1 - t)
        if not (0 < t < 1): continue
        extra = _max([extra, (zMin - (z0 + (z1 - z0) * t) - dz * b) / (4 * b)])
    lift = dz / 4 + extra
    for i in range(n + 1):
        t = i / n
        out.append([t * span, z0 + (z1 - z0) * t + 4 * lift * t * (1 - t)])
    return out


def choice_curve(e):
    """A wire's stand-in path: it clears the edge of each die it bonds to by the drawn tube's width, or less where the
    pad is that close to the edge, so it rises no steeper than 1 in 2. Ends at both heights, zA at the die pad and zB
    at the far end, neither assumed to be the board."""
    span, clear = e.len * 1000, []
    gap = lambda s: min(CHOICE_TUBE_UM, 0.5 * s)
    exit = die_exit(e.die, e.a, e.b, e.len) * 1000
    clear.append([exit, e.zA + gap(exit)])
    if e.toDie:
        back = die_exit(e.toDie, e.b, e.a, e.len) * 1000
        clear.append([span - back, e.zB + gap(back)])
    return choice_path(span, e.zA, e.zB, clear)


def ensure_reserved(S, is_, rx, make):
    "a session saved before these types existed gets them first in the list, with its own types, rules, default and wires left alone"
    if any(is_(t) for t in S.types): return
    clash = next((t for t in S.types if not is_bonder_choice(t) and rx.search(_s(t.name))), None)
    if clash is not None:
        name = clash.name + "_1"
        for w in S.wires:
            if w.type == clash.name: w.type = name
        for r in S.typeRules:
            if r.type == clash.name: r.type = name
        if S.defaultType == clash.name: S.defaultType = name
        clash.name = name
    S.types.insert(0, make())


def ensure_undefined_type(S):
    ensure_reserved(S, is_undefined_type, re.compile(r"^undefined$", re.I), UNDEFINED_TYPE)
    ensure_reserved(S, is_generic_type, re.compile(r"^generic$", re.I), GENERIC_TYPE)


def DEFAULT_TYPES():
    return [
        GENERIC_TYPE(),
        UNDEFINED_TYPE(),
        obj(name="STD25", family="trapezoid", style="ball-wedge", material="Au", d=25, dir="forward", moves="180/0 30/12% -20/35%", interp="spline", colour="#e8b84a"),
        obj(name="PWR33", family="trapezoid", style="ball-wedge", material="Au", d=33, dir="forward", moves="220/0 30/12% -30/40%", interp="spline", colour="#f0764d"),
        obj(name="DOWN25", family="low", style="ball-wedge", material="Au", d=25, dir="forward", moves="110/0 25/20%", interp="spline", colour="#69e28f"),
        obj(name="WEDGE25", family="custom", style="wedge-wedge", material="Al", d=25, dir="forward", moves="70/6% 50/18% -10/30%", interp="polyline", colour="#8ad6fa"),
        obj(name="REV25", family="custom", style="ball-wedge", material="Au", d=25, dir="reverse", moves="470/0 -30/78%", interp="spline", colour="#c5acfb"),
        obj(name="JEDEC4", family="jedec4", style="ball-wedge", material="Au", d=25, dir="forward", moves="200/0 0/12.5%", interp="polyline", colour="#fa8fd8"),
    ]


def _m_shape(h, p):
    dip, q = js_round(to_number(h) * 0.18), _max([1, js_round(to_number(p) / 2)])
    return f"{_s(h)}/0 {_s(-dip)}/{_s(q)}% {_s(dip)}/{_s(q)}%"


FAMILIES = obj(
    triangle=obj(label="Triangle", make=lambda h, p=None: f"{_s(h)}/0"),
    trapezoid=obj(label="Trapezoid", make=lambda h, p=None: f"{_s(h)}/0 0/{_s(p)}%"),
    m=obj(label="M-shape", make=_m_shape),
    low=obj(label="Low", make=lambda h, p=None: f"{_s(js_round(to_number(h) * 0.55))}/0 {_s(js_round(to_number(h) * 0.2))}/{_s(p)}%"),
    jedec4=obj(label="JEDEC 4-point", make=lambda h, p=None: f"{_s(h)}/0 0/12.5%"),
    custom=obj(label="Custom", make=None),
)


# Limits come labelled, because none of them is ours: see planning/wire_bond_lifecycle, section 10.
def DEFAULT_LIMITS():
    return obj(lengthMm=6, angleDeg=45, gapUm=60, edgeUm=40, moldUm=0)


PAD_FOR_WIRE = {25: obj(open=55, pitch=65), 33: obj(open=70, pitch=None)}


# ---- frames ----

def die_to_board(place, x, y):
    a, b = rot(x, y, place.rot)
    return [a + place.x, b + place.y]


def board_to_die(place, x, y):
    return rot(x - place.x, y - place.y, None if place.rot is None else -place.rot)


def die_centre(die):
    return [(die.x0 + die.x1) / 2, (die.y0 + die.y1) / 2]


# ---- several die ----
# S.dies has one slot per die: { id, die, place, ... }. A slot's die is None while it waits for a file.
# S.die and S.place read the selected slot, S.active. Anything about a wire goes through the slots the wire names.
# Nothing here assumes an arrangement: a die can sit anywhere, at any size, over or beside any other.

def placed_dies(S):
    return [d for d in S.dies if d.die]


def die_by_id(S, id):
    return next((d for d in S.dies if d.id == id), None)


def active_die(S):
    return die_by_id(S, S.active) or S.dies[0]


def wire_die_id(S, w):
    if w.die is None:
        p = placed_dies(S)
        return p[0].id if p else None
    return w.die


def is_die_to_die(w) -> bool:
    return w.toPad is not None


def pad_key(id, num) -> str:
    return _s(id) + "\t" + _s(num)


def wire_end_keys(S, w):
    "every pad and land a wire touches, so two wires can be asked whether they share an end"
    k = [pad_key(wire_die_id(S, w), w.pad)]
    if is_die_to_die(w): k.append(pad_key(w.toDie, w.toPad))
    else: k.append("land\t" + _s(w.land))
    return k


def wire_touches_die(S, w, id) -> bool:
    return wire_die_id(S, w) == id or w.toDie == id


def wires_on_pad(S, id, num):
    k = pad_key(id, num)
    return [w for w in S.wires if k in wire_end_keys(S, w)]


# ---- placement tolerance (draft) ----
# One per die, d.place.tol: the diameter in µm of a position tolerance with CZ on the die's bonded pads, to datums A (the
# board's top face), B and C (copper marks, each with m.datum). 0 means none. See SPEC.md and docs/primer/gdt.html.

def tol_of(d):
    return to_number(d.place.tol) if d and d.place and to_number(d.place.tol) > 0 else 0


def any_tol(S) -> bool:
    return any(d.die and truthy(tol_of(d)) for d in S.dies)


def tol_pads(S, d):
    used = {k for w in S.wires for k in wire_end_keys(S, w)}
    P = [p for p in d.die.pads if pad_key(d.id, p.num) in used]
    return P if P else d.die.pads


def tol_clear(S, d):
    """The area a die and its wires cover, lands included, as [x0, y0, x1, y1] in board mm. A tolerance indicator goes
    outside it, off its top-left corner, with a leader in to a pad: drawings keep the indicator in clear space, off the part."""
    P = die_corners(d)
    for w in S.wires:
        if not wire_touches_die(S, w, d.id): continue
        e = wire_ends(S, w)
        if not e: continue
        P.extend([e.a, e.b])
        if e.land:
            l, ax = e.land, land_axis(e.land)
            ux, uy, long, short = ax.ux, ax.uy, ax.long, ax.short
            for s in (-1, 1):
                for t in (-1, 1):
                    P.append([l.x + s * ux * long / 2 - t * uy * short / 2, l.y + s * uy * long / 2 + t * ux * short / 2])
    X, Y = [p[0] for p in P], [p[1] for p in P]
    return [_min(X), _min(Y), _max(X), _max(Y)]


def datum_marks(S):
    out = []
    for k in ("B", "C"):
        m = next((m for m in (S.marks or []) if m.datum == k and m.role != "off"), None)
        if m: out.append(m)
    return out


def datum_letters(S) -> str:
    return _join(["A", *[m.datum for m in datum_marks(S)]], " ")


# Heights in um above the board's top. The attach layer is under the die, except at a custom height, where the number is the die's underside.

def die_support(S, d):
    on = d.place.on
    if not truthy(on) or on == "board" or on == "custom": return None
    sup = die_by_id(S, on)
    return sup if sup and sup.die and sup is not d else None


def die_bottom(S, d, seen=None):
    if d.place.on == "custom": return _max([0, _or0(to_number(d.place.customUm))])
    seen = seen if seen is not None else set()
    seen.add(d.id)
    sup = die_support(S, d)
    return (die_bottom(S, sup, seen) + sup.place.thick if sup and sup.id not in seen else 0) + d.place.attach


def die_top(S, d):
    return die_bottom(S, d) + d.place.thick


def die_base(S, d):
    return die_bottom(S, d) if d.place.on == "custom" else die_bottom(S, d) - d.place.attach


def stacked_on(S, d):
    "the die sitting on this one, directly or through another"
    out, seen = [], {d.id}

    def walk(x):
        for o in S.dies:
            if die_support(S, o) is x and o.id not in seen:
                seen.add(o.id)
                out.append(o)
                walk(o)
    walk(d)
    return out


def stack_order(S):
    "lowest first, each die after whatever it sits on"
    ds = [(d, i, die_bottom(S, d)) for i, d in enumerate(placed_dies(S))]
    return [d for d, i, z in sorted(ds, key=lambda o: (o[2], o[1]))]


def die_corners(d):
    D = d.die
    return [die_to_board(d.place, q[0], q[1]) for q in ([D.x0, D.y0], [D.x1, D.y0], [D.x1, D.y1], [D.x0, D.y1])]


def in_outline(d, q) -> bool:
    x, y = board_to_die(d.place, q[0], q[1])
    return d.die.x0 < x < d.die.x1 and d.die.y0 < y < d.die.y1


def outlines_overlap(a, b) -> bool:
    "separating axes: two outlines at any rotation overlap unless an edge normal of one separates them. Touching doesn't count"
    A, B = die_corners(a), die_corners(b)

    def span(P, n):
        v = [p[0] * n[0] + p[1] * n[1] for p in P]
        return [_min(v), _max(v)]
    for P in (A, B):
        for i in range(2):
            n = [P[i + 1][1] - P[i][1], P[i][0] - P[i + 1][0]]
            s, t, eps = span(A, n), span(B, n), 1e-9 * (abs(n[0]) + abs(n[1]))
            if s[1] <= t[0] + eps or t[1] <= s[0] + eps: return False
    return True


def clip_to_die(d, a, b):
    "the stretch of a straight run a to b that lies over a die's outline, as mm from a, or None if it misses"
    ax, ay = board_to_die(d.place, a[0], a[1])
    bx, by = board_to_die(d.place, b[0], b[1])
    ln = _hypot2(b[0] - a[0], b[1] - a[1])
    t0, t1 = 0, 1
    for o, v, lo, hi in ((ax, bx - ax, d.die.x0, d.die.x1), (ay, by - ay, d.die.y0, d.die.y1)):
        if abs(v) < 1e-12:
            if o <= lo or o >= hi: return None
            continue
        u, w = (lo - o) / v, (hi - o) / v
        if u > w: u, w = w, u
        t0, t1 = _max([t0, u]), _min([t1, w])
        if t0 >= t1: return None
    return [t0 * ln, t1 * ln]


def land_axis(l):
    horizontal = l.w >= l.h
    ux, uy = rot(1, 0, l.rot if horizontal else l.rot + 90)
    return obj(ux=ux, uy=uy, long=_max([l.w, l.h]), short=_min([l.w, l.h]))


def land_bond(l, place, die, bond):
    "where a wire ends on a land. mode 'inner': mm in from the end nearest the die (question 8 in the plan)"
    ax = land_axis(l)
    ux, uy, long = ax.ux, ax.uy, ax.long
    if bond.mode == "centre": return [l.x, l.y]
    cx, cy = die_to_board(place, *die_centre(die))
    e1, e2 = [l.x + ux * long / 2, l.y + uy * long / 2], [l.x - ux * long / 2, l.y - uy * long / 2]
    near1 = _hypot2(e1[0] - cx, e1[1] - cy) < _hypot2(e2[0] - cx, e2[1] - cy)
    inner, sign, d = (e1 if near1 else e2), (-1 if near1 else 1), _min([bond.mm, long / 2])
    return [inner[0] + sign * ux * d, inner[1] + sign * uy * d]


def wire_ends(S, w):
    """A wire is { die, pad, land } from a pad to a land, or { die, pad, toDie, toPad } from a pad to a pad on another
    die. a is always the die, pad end. b is the land, or the far pad. zA and zB are their heights in um."""
    d = die_by_id(S, wire_die_id(S, w))
    pad = d.padBy.get(w.pad) if d and d.die and d.padBy is not None else None
    if not pad: return None
    if w.padOff is not None: a = die_to_board(d.place, pad.x + w.padOff[0], pad.y + w.padOff[1])
    else: a = die_to_board(d.place, pad.x, pad.y)
    zA = die_top(S, d)
    if is_die_to_die(w):
        t = die_by_id(S, w.toDie)
        toPad = t.padBy.get(w.toPad) if t and t.die and t.padBy is not None else None
        if not toPad: return None
        off = w.toPadOff if w.toPadOff is not None else [0, 0]
        b = die_to_board(t.place, toPad.x + off[0], toPad.y + off[1])
        return obj(a=a, b=b, pad=pad, land=None, toPad=toPad, die=d, toDie=t, zA=zA, zB=die_top(S, t),
                   len=_hypot2(b[0] - a[0], b[1] - a[1]))
    land = S.landBy.get(w.land) if S.landBy is not None else None
    if not land: return None
    if w.landOff is not None:
        ax = land_axis(land)
        b = [land.x + ax.ux * w.landOff[0] - ax.uy * w.landOff[1], land.y + ax.uy * w.landOff[0] + ax.ux * w.landOff[1]]
    else: b = land_bond(land, d.place, d.die, S.bond)
    return obj(a=a, b=b, pad=pad, land=land, toPad=None, die=d, toDie=None, zA=zA, zB=0, len=_hypot2(b[0] - a[0], b[1] - a[1]))


def far_net(e):
    "the net at the far end of a wire"
    return e.land.net if e.land else e.toPad.net


def wire_labels(S, e):
    "how a wire's two ends are named. Die names appear once there is more than one die"
    many = len(placed_dies(S)) > 1
    return obj(
        **{"from": (e.die.id + "." if many else "") + _s(e.pad.num),
           "fromWords": (e.die.id + " pad " if many else "pad ") + _s(e.pad.num),
           "to": _s(e.land.id) if e.land else e.toDie.id + "." + _s(e.toPad.num),
           "toWords": "land " + _s(e.land.id) if e.land else e.toDie.id + " pad " + _s(e.toPad.num)})


def norm_net(s):
    if not truthy(s): return None
    s = re.sub(r"^/", "", _s(s), count=1)
    if re.fullmatch(r"(D?VSS|GND)", s, re.I | re.A): return "GND"
    if re.fullmatch(r"(D?VDD|VDD_\w+|PWR_AUX_\d+)", s, re.I | re.A): return "VDD"
    m = re.fullmatch(r"(\w+?)_?PAD(?:\[(\d+)\])?", s, re.A)
    if m: s = m[1] + ("_" + m[2] if m[2] else "")
    s = re.sub(r"^analog_", "an_", s, count=1)
    return re.sub(r"^input_", "in_", s, count=1)


def nets_agree(padNet, padNum, landNet):
    "True, False, or None when the two ends can't be compared. A land net 'pad_k' names die pad k, counted from zero"
    ln, pn = norm_net(landNet), norm_net(padNet)
    k = re.fullmatch(r"pad_(\d+)", ln, re.A) if ln else None
    if k: return to_number(k[1]) + 1 == to_number(padNum)
    if not ln or not pn: return None
    return ln == pn


def ends_agree(e):
    "the same question for a wire's two ends, whichever kind of far end it has"
    if e.land: return nets_agree(e.pad.net, e.pad.num, e.land.net)
    a, b = norm_net(e.pad.net), norm_net(e.toPad.net)
    return a == b if a and b else None


# ---- type rules ----

def type_for(S, net):
    for r in S.typeRules:
        if not truthy(r.match): continue
        hit = False
        try: hit = re.search(_s(r.match), re.sub(r"^/", "", _s(net) if truthy(net) else "", count=1)) is not None
        except re.error: pass  # a half-typed pattern matches nothing
        if hit and any(t.name == r.type for t in S.types): return r.type
    if truthy(S.defaultType) and any(t.name == S.defaultType for t in S.types): return S.defaultType
    return S.types[0].name if S.types else None


def mk_wire(S, pad, land, extra=None):
    return obj(obj(die=S.active, pad=pad.num, land=land.id, type=type_for(S, pad.net if truthy(pad.net) else land.net)), extra)


def mk_die_wire(S, dieId, pad, toDie, toPad, extra=None):
    return obj(obj(die=dieId, pad=pad.num, land=None, toDie=toDie, toPad=toPad.num,
                   type=type_for(S, pad.net if truthy(pad.net) else toPad.net)), extra)


# ---- regimes ----
# Each runs for the selected die, S.die, against the lands. Lands another die's wires hold are left free where the rule allows a choice.

def lands_held_by_others(S):
    return {w.land for w in S.wires if not is_die_to_die(w) and wire_die_id(S, w) != S.active}


def _by_ord(S):
    return {l.ord: l for l in S.lands if l.ord is not None}


def regime_number(S, offset):
    byOrd, out = _by_ord(S), []
    for i, p in enumerate(S.die.pads):
        n = parse_int(p.num, 10)
        l = byOrd.get((i + 1 if math.isnan(n) else n) + offset)
        if l: out.append(mk_wire(S, p, l))
    return out


def regime_nets(S):
    pairs = []
    for p in S.die.pads:
        ax, ay = die_to_board(S.place, p.x, p.y)
        for l in S.lands:
            if nets_agree(p.net, p.num, l.net) is True: pairs.append(obj(p=p, l=l, d=_hypot2(l.x - ax, l.y - ay)))
    pairs.sort(key=lambda q: q.d)
    used, usedL, out = set(), lands_held_by_others(S), []
    for q in pairs:
        if q.p.num not in used and q.l.id not in usedL:
            used.add(q.p.num)
            usedL.add(q.l.id)
            out.append(mk_wire(S, q.p, q.l))
    # Supplies may share a land: a pad left over after one-to-one pairing goes to its nearest land on the same net.
    for q in pairs:
        if q.p.num not in used:
            used.add(q.p.num)
            out.append(mk_wire(S, q.p, q.l))
    # A named pad with no land on its net goes to the nearest pad on another die with the same net.
    usedFar = set()
    for w in S.wires:
        if not wire_touches_die(S, w, S.active):
            for k in wire_end_keys(S, w): usedFar.add(k)
    for p in S.die.pads:
        pn = norm_net(p.net)
        if p.num in used or not pn: continue
        ax, ay = die_to_board(S.place, p.x, p.y)
        best, bd = None, INF
        for d in placed_dies(S):
            if d.id == S.active: continue
            for q in d.die.pads:
                if norm_net(q.net) != pn or pad_key(d.id, q.num) in usedFar: continue
                bx, by = die_to_board(d.place, q.x, q.y)
                v = _hypot2(bx - ax, by - ay)
                if v < bd: bd, best = v, obj(d=d, q=q)
        if best:
            used.add(p.num)
            usedFar.add(pad_key(best.d.id, best.q.num))
            out.append(mk_die_wire(S, S.active, p, best.d.id, best.q))
    return out


def regime_ring(S):
    """Geometry only, no names and no numbers: both rings in angular order around the die, paired without crossing at
    the rotation that gives the shortest total wire. Pads or lands may be skipped when the counts differ."""
    die = S.die
    cx, cy = die_to_board(S.place, *die_centre(die))
    ang = lambda x, y: math.atan2(y - cy, x - cx)
    pads = []
    for p in die.pads:
        b = die_to_board(S.place, p.x, p.y)
        pads.append(obj(p=p, x=b[0], y=b[1], t=ang(b[0], b[1])))
    pads.sort(key=lambda o: o.t)
    held = lands_held_by_others(S)
    lands = []
    for l in S.lands:
        if l.id in held: continue
        b = land_bond(l, S.place, die, S.bond)
        lands.append(obj(l=l, x=b[0], y=b[1], t=ang(b[0], b[1])))
    lands.sort(key=lambda o: o.t)
    N, M = len(pads), len(lands)
    if not N or not M: return []
    C = [[_hypot2(a.x - b.x, a.y - b.y) for b in lands] for a in pads]
    SKIP = 1e4  # leaving a pad or land out is allowed only when the counts force it
    best, bestPairs = INF, []
    for off in range(M):
        if N == M:
            tot = 0
            for i in range(N): tot += C[i][(i + off) % M]
            if tot < best: best, bestPairs = tot, [[i, (i + off) % M] for i in range(N)]
            continue
        dp = [[INF] * (M + 1) for _ in range(N + 1)]
        frm = [[0] * (M + 1) for _ in range(N + 1)]
        dp[0][0] = 0
        jskip = SKIP if N > M else 0
        for i in range(N + 1):
            for j in range(M + 1):
                v = dp[i][j]
                if v == INF: continue
                if i < N and j < M:
                    c = v + C[i][(j + off) % M]
                    if c < dp[i + 1][j + 1]: dp[i + 1][j + 1], frm[i + 1][j + 1] = c, 1
                if j < M and v + jskip < dp[i][j + 1]: dp[i][j + 1], frm[i][j + 1] = v + jskip, 2
                if i < N and v + SKIP < dp[i + 1][j]: dp[i + 1][j], frm[i + 1][j] = v + SKIP, 3
        if dp[N][M] < best:
            best = dp[N][M]
            pairs, i, j = [], N, M
            while i or j:
                f = frm[i][j]
                if f == 1:
                    pairs.append([i - 1, (j - 1 + off) % M])
                    i -= 1
                    j -= 1
                elif f == 2: j -= 1
                else: i -= 1
            bestPairs = pairs[::-1]
    return [mk_wire(S, pads[i].p, lands[j].l) for i, j in bestPairs]


def regime_board(S):
    "the board speaks for all of its die at once, so this one isn't limited to the selected die"
    out, placed = [], placed_dies(S)

    def pad_end(raw):
        "'D2.7' means pad 7 of the die called D2"
        for d in placed:
            if raw.startswith(d.id + "."):
                pad = d.padBy.get(raw[len(d.id) + 1:])
                if pad: return obj(d=d, pad=pad)
        return None
    for w in S.boardWires or []:
        fromRaw = _s(w.get("from")) if truthy(w.get("from")) else ""
        toRaw = _s(w.to) if truthy(w.to) else ""
        # With one die, the name in front of the pad number doesn't matter: someone else's board may call its die anything.
        frm = pad_end(fromRaw)
        if not frm and len(placed) == 1:
            pad = placed[0].padBy.get(fromRaw.split(".")[-1])
            if pad: frm = obj(d=placed[0], pad=pad)
        if not frm: continue
        # A board that names no type we can read has said nothing about the wire, so no rule or default speaks for it.
        type = w.type if any(t.name == w.type for t in S.types) else UNDEFINED
        far = pad_end(toRaw) if w.toKind == "die" or toRaw not in S.landBy else None
        if far:
            out.append(mk_die_wire(S, frm.d.id, frm.pad, far.d.id, far.pad, obj(type=type, seq=w.seq)))
            continue
        if w.toKind == "die": continue
        land = S.landBy.get(toRaw) or S.landBy.get(toRaw.split(".")[-1]) or next((l for l in S.lands if l.ref == toRaw), None)
        if land: out.append(obj(die=frm.d.id, pad=frm.pad.num, land=land.id, type=type, seq=w.seq))
    return out


def regime_drawn(S):
    out, tol, used = [], 0.15, set()
    for ln in S.drawn or []:
        ends = [[ln[0], ln[1]], [ln[2], ln[3]]]

        def near_land(e):
            b, d = None, INF
            for l in S.lands:
                v = point_to_land(e, l)
                if v < d: d, b = v, l
            return b, d

        def near_pad(e):
            b, d = None, INF
            for p in S.die.pads:
                q = die_to_board(S.place, p.x, p.y)
                v = _hypot2(e[0] - q[0], e[1] - q[1]) - _max([p.w, p.h]) / 2
                if v < d: d, b = v, p
            return b, d
        l0, ld0 = near_land(ends[0])
        l1, ld1 = near_land(ends[1])
        landEnd = 0 if ld0 <= ld1 else 1
        l, ld = (l1, ld1) if landEnd else (l0, ld0)
        p, pd = near_pad(ends[1 - landEnd])
        if l and p and ld <= tol and pd <= tol and p.num not in used:
            used.add(p.num)
            out.append(mk_wire(S, p, l))
    return out


REGIMES = {
    "number": obj(label="Number rule", what="Die pad n goes to land n + offset. Needs pin 1 and a direction, nothing more.",
                  run=lambda S: regime_number(S, S.numberOffset or 0)),
    "ring": obj(label="Shortest ring", what="Angular order around the die, at the rotation with the least wire. Needs no names or numbers.",
                run=regime_ring),
    "nets": obj(label="Net names", what="Pads and lands on the same net. Needs GDS labels or pad nets, and named lands.",
                run=regime_nets),
    "board": obj(label="From the board", what="Wires already in the board as wb_ footprints. Geometry is recalculated.",
                 run=regime_board, needs=lambda S: len(S.boardWires or []) > 0),
    "drawn": obj(label="Drawn lines", what="Comment-layer lines in the substrate footprint, snapped to a pad and land within 0.15 mm.",
                 run=regime_drawn, needs=lambda S: len(S.drawn or []) > 0),
}


def point_to_land(e, l):
    ax = land_axis(l)
    ux, uy, long, short = ax.ux, ax.uy, ax.long, ax.short
    dx, dy = e[0] - l.x, e[1] - l.y
    a, b = abs(dx * ux + dy * uy) - long / 2, abs(-dx * uy + dy * ux) - short / 2
    return _max([a, b, 0])


# ---- measuring ----

# seg_cross and seg_dist run for every pair of wires in every check, so they're written out on plain numbers. The
# arithmetic is the bench's, in the same order: o(p, q, r) = (q0 - p0)(r1 - p1) - (q1 - p1)(r0 - p0).
def seg_cross(a, b, c, d) -> bool:
    ax, ay, bx, by, cx, cy, dx, dy = a[0], a[1], b[0], b[1], c[0], c[1], d[0], d[1]
    ux, uy = bx - ax, by - ay
    if not ((ux * (cy - ay) - uy * (cx - ax)) * (ux * (dy - ay) - uy * (dx - ax)) < 0): return False
    vx, vy = dx - cx, dy - cy
    return (vx * (ay - cy) - vy * (ax - cx)) * (vx * (by - cy) - vy * (bx - cx)) < 0


def _pt(px, py, sx, sy, ex, ey):
    "seg_dist's pt: from point p to the segment s e"
    dx, dy = ex - sx, ey - sy
    l = dx * dx + dy * dy
    if l != 0 and l == l:
        v = ((px - sx) * dx + (py - sy) * dy) / l
        t = v if 0 < v < 1 else 1 if v >= 1 else math.nan if v != v else 0   # Math.max(0, Math.min(1, v))
    else: t = 0
    return _hypot2(px - sx - t * dx, py - sy - t * dy)


def seg_dist(a, b, c, d):
    if seg_cross(a, b, c, d): return 0
    ax, ay, bx, by, cx, cy, dx, dy = a[0], a[1], b[0], b[1], c[0], c[1], d[0], d[1]
    return _min((_pt(ax, ay, cx, cy, dx, dy), _pt(bx, by, cx, cy, dx, dy), _pt(cx, cy, ax, ay, bx, by), _pt(dx, dy, ax, ay, bx, by)))


_NORMALS = {"B": [0, 1], "T": [0, -1], "L": [-1, 0], "R": [1, 0]}


def pad_angle(S, e):
    """Angle between a wire and the normal of the die edge its pad sits on, in the board frame. With a pad at each end,
    the worse of the two. The normal points out of the die, unless the wire's other end is over that same die, as from
    a die stacked on it: then it points in."""
    def at(pad, d, frm, to):
        n, k = _NORMALS.get(pad.side, [0, 1]), -1 if in_outline(d, to) else 1
        nx, ny = rot(k * n[0], k * n[1], d.place.rot)
        L = e.len if truthy(e.len) else 1
        dx, dy = (to[0] - frm[0]) / L, (to[1] - frm[1]) / L
        return math.acos(_max([-1, _min([1, nx * dx + ny * dy])])) * 180 / math.pi
    near = at(e.pad, e.die, e.a, e.b)
    return _max([near, at(e.toPad, e.toDie, e.b, e.a)]) if e.toPad else near


def die_exit(slot, frm, to, len):
    "how far along a run it leaves a die's outline, measured from the end on that die, in mm"
    ax, ay = board_to_die(slot.place, frm[0], frm[1])
    bx, by = board_to_die(slot.place, to[0], to[1])
    d, L = slot.die, len if truthy(len) else 1
    ux, uy, ts = (bx - ax) / L, (by - ay) / L, []
    if abs(ux) > 1e-9: ts.extend([(d.x0 - ax) / ux, (d.x1 - ax) / ux])
    if abs(uy) > 1e-9: ts.extend([(d.y0 - ay) / uy, (d.y1 - ay) / uy])
    pos = [t for t in ts if t > 1e-9]
    return _min(pos) if pos else 0


def type_of(S, name):
    return (next((t for t in S.types if t.name == name), None) or next((t for t in S.types if is_undefined_type(t)), None)
            or (S.types[0] if S.types else None))


def _index(xs, v):
    "Array.prototype.indexOf: -1 when v is not there, as for NaN"
    for i, x in enumerate(xs):
        if x == v: return i
    return -1


def wire_edges(S, e, rawPts, zOf, span, reverse):
    """Where a wire's loop meets the die it runs over, as { d, s, z, ref, clear, kind }, with s in um from end a. On a
    die it bonds to, that's the edge it crosses. A wire that never leaves that die's outline crosses no edge of it. Any
    other die in its way is measured over the whole stretch above it, against the top, or the underside if the wire
    runs beneath an overhang."""
    out = []
    exit = die_exit(e.die, e.a, e.b, e.len) * 1000

    def edge(d, s, ref):
        z = zOf(s)
        out.append(obj(d=d, s=s, z=z, ref=ref, clear=z - ref, kind="edge"))
    if not e.toDie or exit < span: edge(e.die, exit, e.zA)
    if e.toDie:
        back = die_exit(e.toDie, e.b, e.a, e.len) * 1000
        if back < span: edge(e.toDie, span - back, e.zB)
    if not out: edge(e.die, exit, e.zA)
    for d in placed_dies(S):
        if d is e.die or d is e.toDie: continue
        iv = clip_to_die(d, e.a, e.b)
        if not iv: continue
        s0, s1 = iv[0] * 1000, iv[1] * 1000
        ss = [s0, s1, *[s for s in ((span - p[0]) if reverse else p[0] for p in rawPts) if s0 < s < s1]]
        zs = [zOf(s) for s in ss]
        hi, base = _max(zs), die_base(S, d)
        if hi <= base:
            i = _index(zs, hi)
            out.append(obj(d=d, s=ss[i] if i >= 0 else None, z=hi, ref=base, clear=base - hi, kind="under", s0=s0, s1=s1))
            continue
        lo, top = _min(zs), die_top(S, d)
        i = _index(zs, lo)
        out.append(obj(d=d, s=ss[i] if i >= 0 else None, z=lo, ref=top, clear=lo - top, kind="over", s0=s0, s1=s1))
    return out


def wire_profile(S, w, e):
    """Everything the views and checks need about one wire. Heights are um above the board's top surface: zTop at the
    die pad end, zEnd at the far end."""
    type = type_of(S, w.type)
    choice = is_bonder_choice(type)
    zTop, zEnd = e.zA, e.zB
    # A bonder's choice wire has no direction either: its path runs from end a, the die pad, to end b.
    span, reverse = e.len * 1000, not choice and type.dir == "reverse"
    baseZ, dz = (zEnd, zTop - zEnd) if reverse else (zTop, zEnd - zTop)
    stand = choice_curve(e) if choice else None
    rawPts = [[p[0], p[1] - baseZ] for p in stand] if choice else loop_pts(type.moves, span, dz)
    zOf = lambda s: z_at(rawPts, span - s if reverse else s) + baseZ
    exit = die_exit(e.die, e.a, e.b, e.len) * 1000
    edges = wire_edges(S, e, rawPts, zOf, span, reverse)
    worst = reduce(lambda m, x: x if x["clear"] < m["clear"] else m, edges)
    peak = _max([p[1] for p in rawPts]) + baseZ
    curve = stand if choice else [[p[0], p[1] + baseZ] for p in loop_curve(type, span, dz)]
    # choice gates every check that needs a wire size or loop, and undef is kept equal to it for code written before
    # GENERIC. generic and dashed say how to draw it: GENERIC solid, UNDEFINED dashed, along the same path.
    return obj(type=type, choice=choice, undef=choice, generic=is_generic_type(type), dashed=is_undefined_type(type), span=span,
               reverse=reverse, zTop=zTop, zEnd=zEnd, exit=exit, edges=edges, worst=worst, clearance=worst["clear"], peak=peak,
               curve=curve, zOf=zOf, firstAtDie=not reverse)


def measure(S, wires):
    rows = []
    for w in wires:
        e = wire_ends(S, w)
        if e: rows.append(obj(w=w, e=e))
    cross = agree = compared = 0
    total = longest = worstAngle = 0
    padsUsed, padsOn = set(), Obj()

    def use(id, num):
        k = pad_key(id, num)
        if k not in padsUsed:
            padsUsed.add(k)
            padsOn[id] = (padsOn.get(id) or 0) + 1
    for i, r in enumerate(rows):
        w, e = r.w, r.e
        total += e.len
        longest = _max([longest, e.len])
        worstAngle = _max([worstAngle, pad_angle(S, e)])
        use(e.die.id, w.pad)
        if e.toDie: use(e.toDie.id, w.toPad)
        ok = ends_agree(e)
        if ok is not None:
            compared += 1
            if ok: agree += 1
        for j in range(i + 1, len(rows)):
            if seg_cross(e.a, e.b, rows[j].e.a, rows[j].e.b): cross += 1
    return obj(wires=len(rows), total=total, longest=longest, worstAngle=worstAngle, cross=cross, agree=agree,
               compared=compared, padsUsed=len(padsUsed), padsOn=padsOn, estimate=any(is_bonder_choice_wire(S, r.w) for r in rows))


def stack_checks(S, add):
    "facts about how the die sit, which need no wire: they hold whatever anyone bonds. Silent with one die"
    dies = placed_dies(S)
    if len(dies) < 2: return
    clash = []
    for i in range(len(dies)):
        for j in range(i + 1, len(dies)):
            a, b = dies[i], dies[j]
            if die_bottom(S, a) < die_top(S, b) - 1e-6 and die_bottom(S, b) < die_top(S, a) - 1e-6 and outlines_overlap(a, b):
                clash.append(a.id + " and " + b.id)
    add("overlap", "Die overlapping at the same height", "Geometry", "fail" if clash else "ok", ", ".join(clash) if clash else "none", [],
        "Both outline and height range overlap, so these die are in the same space.")
    adrift = [d for d in dies if die_support(S, d) and not outlines_overlap(d, die_support(S, d))]
    if adrift:
        add("support", "Die not over what it sits on", "Geometry", "warn", ", ".join(f"{d.id} on {_s(d.place.on)}" for d in adrift), [],
            "Its height comes from that die, but the outlines do not overlap.")


def check(S):
    L, out, rows = S.limits, [], []
    for w in S.wires:
        e = wire_ends(S, w)
        if e: rows.append(obj(w=w, e=e, prof=wire_profile(S, w, e)))

    def add(id, label, source, status, value, wires=None, detail=None, limitKey=None, unit=None):
        out.append(obj(id=id, label=label, source=source, status=status, value=value, wires=wires if wires is not None else [],
                       detail=detail, limitKey=limitKey, unit=unit))
    fmt = lambda v, d=2: _fx(v, d)
    dies = placed_dies(S)
    many = len(dies) > 1
    if not rows:
        stack_checks(S, add)
        return obj(rows=rows, list=out)

    # Pairing and endpoints are known for every wire, so those checks see them all. Anything that needs the wire's size
    # or loop only sees wires that have them. The rest are counted as not checked, which never reads as a pass.
    # Generic and undefined wires both leave the wire and loop to the bonder, so prof.choice gates both the same way.
    specified = [r for r in rows if not r.prof.choice]
    open_ = len(rows) - len(specified)
    unknown = f"{open_} left to the bonder, not checked" if open_ else ""

    def judged(id, label, source, status, value, wires, detail, limitKey=None, unit=None):
        if not specified:
            add(id, label, source, "na", f"not checked: {open_} left to the bonder", [], "It needs the wire or loop, which are the bonder's call. " + detail, limitKey, unit)
        else:
            add(id, label, source, status, f"{value}; {unknown}" if unknown else value, wires, detail, limitKey, unit)
            out[-1].notChecked = open_
    if open_:
        gen = len([r for r in rows if r.prof.generic])
        und = open_ - gen
        add("undefined", "Wires left to the bonder", "This session", "info", f"{open_} of {len(rows)}", [r.w for r in rows if r.prof.choice],
            f"{gen} generic, chosen to be left to the bonder, and {und} undefined, where nothing was said. Pad and land are set. Wire and loop are not, so their drawn paths are stand-ins and their lengths are estimates.")

    bad = [r for r in rows if r.e.len > L.lengthMm]
    # What is measured, and what the limit is: a service maximum for one wire, not a physical law. See docs/wire_bond_design_rules.svg.
    add("length", "Wire length, straight bond to bond", "Europractice, 25 µm Au", "warn" if bad else "ok",
        f"longest {fmt(_max([r.e.len for r in rows]))} mm{', estimate' if open_ else ''}", [r.w for r in bad],
        f"{len(bad)} over {fmt(L.lengthMm, 1)} mm. Measures the straight plan distance from first bond to second bond; the wire itself is longer by its loop. The limit is a vendor's standard service maximum for 25 µm Au ball wire, not a physical limit"
        + (", so for a wire left to the bonder it is only a guide" if open_ else ""), "lengthMm", "mm")

    bad = [r for r in rows if pad_angle(S, r.e) > L.angleDeg]
    add("angle", "Angle from pad normal", "Europractice", "warn" if bad else "ok", f"worst {fmt(_max([pad_angle(S, r.e) for r in rows]), 1)}°",
        [r.w for r in bad], f"{len(bad)} over the limit", "angleDeg", "°")

    crossed = _Ids()
    # Two wires leaving one die to the board are at the same level, so a crossing in plan is a crossing. Any other pair
    # may pass at different heights, so those are compared by height.
    sameLevel = lambda a, b: not a.e.toDie and not b.e.toDie and a.e.die is b.e.die
    overCross = []
    minGap, gapBad, gapUm = INF, _Ids(), L.gapUm
    ends = [(r.e.a, r.e.b, wire_end_keys(S, r.w)) for r in rows]   # what the loop reads, read once
    for i in range(len(rows)):
        a, (aa, ab, ka) = rows[i], ends[i]
        for j in range(i + 1, len(rows)):
            b, (ba, bb, kb) = rows[j], ends[j]
            if seg_cross(aa, ab, ba, bb):
                if sameLevel(a, b):
                    crossed.add(a.w)
                    crossed.add(b.w)
                else: overCross.append([a, b])
            if ka[0] == kb[0] or ka[1] == kb[1] or ka[0] == kb[1] or ka[1] == kb[0]: continue
            g = seg_dist(aa, ab, ba, bb) * 1000
            if g < minGap: minGap = g
            if g < gapUm:
                gapBad.add(a.w)
                gapBad.add(b.w)
    add("cross", "Crossings in plan view", "Europractice", "fail" if len(crossed) > R.value(S, "crossings") else "ok",
        f"{len(crossed)} wires cross" if len(crossed) else "none", list(crossed),
        "Compares wires from one die to the board. The next row covers every other pair." if many else "")
    if many:
        # No limit exists for wires passing over each other, so the only number used is the wire gap we already have.
        closest, unknownPairs = INF, 0
        close, seen = _Ids(), _Ids()
        for a, b in overCross:
            seen.add(a.w)
            seen.add(b.w)
            if a.prof.choice or b.prof.choice:
                unknownPairs += 1
                continue

            def at(q, a=a, b=b):
                dx, dy = q.e.b[0] - q.e.a[0], q.e.b[1] - q.e.a[1]
                o = b if q is a else a
                ox, oy = o.e.b[0] - o.e.a[0], o.e.b[1] - o.e.a[1]
                den = dx * oy - dy * ox
                return ((o.e.a[0] - q.e.a[0]) * oy - (o.e.a[1] - q.e.a[1]) * ox) / den if truthy(den) else 0
            sep = abs(a.prof.zOf(at(a) * a.prof.span) - b.prof.zOf(at(b) * b.prof.span)) - (a.prof.type.d + b.prof.type.d) / 2
            closest = _min([closest, sep])
            if sep < L.gapUm:
                close.add(a.w)
                close.add(b.w)
        bits = []
        if overCross: bits.append(f"{len(overCross)} crossing{'s' if len(overCross) > 1 else ''}")
        if closest < INF: bits.append(f"closest {fmt(closest, 0)} µm apart")
        if unknownPairs: bits.append(f"{unknownPairs} left to the bonder, not compared")
        add("crossz", "Crossings between different die", "wirebond.svg example rule", "fail" if len(close) else "warn" if unknownPairs else "ok",
            ", ".join(bits) if bits else "none", list(close) if len(close) else list(seen),
            "Where two wires cross in plan and their die or far ends differ, this compares loop heights as drawn, less the wire sizes, with the wire to wire gap limit. A generic or undefined wire has no loop to compare.")
        out[-1].notChecked = unknownPairs
    add("gap", "Wire to wire gap", "wirebond.svg example rule", "warn" if len(gapBad) else "ok", "one wire" if minGap == INF else f"smallest {fmt(minGap, 0)} µm",
        list(gapBad), "Plan view only, across every die: it ignores loop height and stack height." if many else "Plan view only: it ignores loop height.", "gapUm", "µm")
    if minGap < INF: out[-1].num = minGap  # in µm, for zone_check

    bad = [r for r in specified if r.prof.clearance < L.edgeUm]
    judged("edge", "Clearance at die edge", "wirebond.svg example rule", "fail" if bad else "ok", f"lowest {fmt(_min([r.prof.clearance for r in specified]), 0)} µm",
           [r.w for r in bad], "Loop height above each die the wire crosses: at the edge of a die it bonds to, and along the whole stretch over any other. Beneath an overhang, the gap to its underside." if many else "Loop height above the die where the wire leaves it.",
           "edgeUm", "µm")
    if specified: out[-1].num = _min([r.prof.clearance for r in specified])
    if many:
        over = [r for r in rows if any(x.kind != "edge" for x in r.prof.edges)]
        if over: add("overdie", "Wires running over another die", "Geometry", "info", f"{len(over)} of {len(rows)}", [r.w for r in over],
                     "In plan, these pass above or below a die they do not bond to.")

    # Pad opening and pad pitch are numbers about the die, not the wire, so they run on every wired pad, as length does.
    # Both are quoted for 25 µm Au; the rules per wire diameter, which need a real wire, are in rule_checks.
    padMinUm, tooSmall = R.value(S, "padMin"), []
    smallest = INF
    for r in rows:
        for p in ([r.e.pad, r.e.toPad] if r.e.toPad else [r.e.pad]):
            s = _min([p.w, p.h]) * 1000
            smallest = _min([smallest, s])
            if s < padMinUm - 1e-6 and not _has(tooSmall, r.w): tooSmall.append(r.w)
    add("padsize", "Die pad opening, smallest side", "Europractice", "warn" if tooSmall else "ok", f"smallest {fmt(smallest, 0)} µm", tooSmall,
        f"{len(tooSmall)} wires on a pad under {fmt(padMinUm, 0)} µm. Quoted for 25 µm Au ball; 33 µm wants 70 µm"
        + (", so for a wire left to the bonder it is only a guide" if open_ else ""), "padMin", "µm")

    padPitchUm, wiredPads, tight = R.value(S, "padPitch"), {}, set()
    for r in rows:
        wiredPads[pad_key(r.e.die.id, r.w.pad)] = r.e.die
        if r.e.toDie: wiredPads[pad_key(r.e.toDie.id, r.w.toPad)] = r.e.toDie
    pitchMin = INF
    for d in dies:
        onDie = [p for p in d.die.pads if pad_key(d.id, p.num) in wiredPads]
        xy = [(p.x, p.y) for p in onDie]
        for i in range(len(onDie)):
            near = INF
            for j in range(len(onDie)):
                if i != j: near = _min([near, _hypot2(xy[i][0] - xy[j][0], xy[i][1] - xy[j][1])])
            if near < INF:
                pitchMin = _min([pitchMin, near * 1000])
                if near * 1000 < padPitchUm - 1e-6: tight.add(pad_key(d.id, onDie[i].num))
    if pitchMin < INF:
        add("pitch", "Die pad pitch", "Europractice", "warn" if tight else "ok", f"smallest {fmt(pitchMin, 0)} µm",
            [r.w for r in rows if any(k in tight for k in wire_end_keys(S, r.w))],
            "Centre to centre, between wired pads on one die. Quoted for 25 µm Au ball; 33 µm wants 80 µm.", "padPitch", "µm")

    def on_pad(p, d, q):
        x, y = board_to_die(d.place, q[0], q[1])
        return abs(x - p.x) <= p.w / 2 + 1e-6 and abs(y - p.y) <= p.h / 2 + 1e-6
    offPad = [r for r in rows if not on_pad(r.e.pad, r.e.die, r.e.a) or (r.e.toPad and not on_pad(r.e.toPad, r.e.toDie, r.e.b))]
    offLand = [r for r in rows if r.e.land and point_to_land(r.e.b, r.e.land) > 1e-6]
    add("onpad", "First bond on its pad, second on its land", "SPEC.md", "fail" if len(offPad) + len(offLand) else "ok",
        f"{len(offPad)} off pad, {len(offLand)} off land" if len(offPad) + len(offLand) else "all on target", [r.w for r in offPad + offLand], "")

    mism, cmp = [], []
    for r in rows:
        a = ends_agree(r.e)
        if a is not None:
            cmp.append(r)
            if not a: mism.append(r.w)
    add("nets", "Net at each end of a wire" if many else "Pad net against land net", "SPEC.md", "na" if not cmp else "warn" if mism else "ok",
        f"{len(cmp) - len(mism)} of {len(cmp)} agree" if cmp else "nothing to compare", mism, "" if cmp else "Needs names on the pads and on the lands.")

    if L.moldUm > 0:
        bad = [r for r in specified if r.prof.peak > L.moldUm]
        judged("mold", "Loop top under the glob top", "SPEC.md", "fail" if bad else "ok", f"highest {fmt(_max([r.prof.peak for r in specified]), 0)} µm",
               [r.w for r in bad], "", "moldUm", "µm")
        # The stack's own height is known whoever bonds it, so wires left to the bonder don't hold this back.
        if many:
            tall = reduce(lambda m, d: d if die_top(S, d) > die_top(S, m) else m, dies)
            add("moldstack", "Top of the die stack under the glob top", "Geometry", "fail" if die_top(S, tall) > L.moldUm else "ok",
                f"{tall.id} at {fmt(die_top(S, tall), 0)} µm", [], "The highest die top, before any wire.")
    onLand = [r for r in rows if r.e.land and any(in_outline(d, r.e.b) for d in dies)]
    if onLand: add("underdie", "Second bond under the die", "wirebond.svg", "fail", f"{len(onLand)} wires", [r.w for r in onLand],
                   "The land is covered by the die at this placement.")

    # The same thing one level up: a wired pad with a higher die over it.
    def covers(end, own):
        return next((d for d in dies if d is not own and die_base(S, d) >= die_top(S, own) - 1e-6 and in_outline(d, end)), None)
    buried = [r for r in rows if covers(r.e.a, r.e.die) or (r.e.toDie and covers(r.e.b, r.e.toDie))]
    if buried: add("underupper", "Bonded pad under a higher die", "wirebond.svg", "fail", f"{len(buried)} wires", [r.w for r in buried],
                   "A pad with a wire is covered by a die above it at this placement. Whether it could be bonded before that die goes on is not judged here.")
    stack_checks(S, add)

    used = set()
    for r in rows:
        used.add(pad_key(r.e.die.id, r.w.pad))
        if r.e.toDie: used.add(pad_key(r.e.toDie.id, r.w.toPad))
    free, all_ = [], sum(len(d.die.pads) for d in dies)
    for d in dies:
        for p in d.die.pads:
            if pad_key(d.id, p.num) not in used: free.append(d.id + "." + _s(p.num) if many else p.num)
    add("unbonded", "Die pads with no wire", "Info", "info" if free else "ok", f"{len(free)} of {all_}" if free else "all bonded", [],
        f"Pads {_join(free[:16], ', ')}{', …' if len(free) > 16 else ''}" if free else "")
    usedL = {r.w.land for r in rows}
    freeL = [l for l in S.lands if l.id not in usedL]
    add("unusedland", "Lands with no wire", "Info", "info" if freeL else "ok", f"{len(freeL)} of {len(S.lands)}" if freeL else "all used", [], "")
    # F1 in SPEC.md, for the board: the substrate's copper marks picked to align, and fiducial footprints elsewhere on the board.
    if S.substrate:
        sel = S.substrate.selected
        ring = S.substrate.board.fps[sel] if sel is not None and sel >= 0 else None
        marked = _Ids(m.fp for m in (S.marks or []))
        names = [m.id for m in (S.marks or []) if m.role == "align"]
        if S.substrate.board.kind == "board":
            from . import kicad
            for f in kicad.fiducial_footprints(S.substrate.board, lambda fp: fp is ring or fp.layer != "F.Cu" or marked.has(fp)):
                if f.role == "align": names.append(f.fp.ref)
        add("fids", "Board fiducials to align to", "wirebond.svg F1", "ok" if len(names) >= 2 else "warn",
            f"{len(names)}: {_join(names, ', ')}" if names else "none", [],
            "The bonder finds the board by these before the second bonds." if len(names) >= 2 else "With fewer than two, the bonding house picks its own. Click a copper mark in the plan to use it as one.")
    rule_checks(S, rows, add, judged)
    R.decorate(S, out)
    return obj(rows=rows, list=out)


# ---- the die at the edges of its placement tolerance zone ----
# A bonder that finds the die by vision puts each first bond where the die is, and each second bond where the land is.
# So each die with a tolerance is moved to the edge of its zone eight ways, and turned each way by the most the zone
# allows, with every second bond held where it is drawn, and every check runs again. What comes out worse than at the
# placement drawn is what the tolerance costs. Several die, turned die and stacked die are checked as check() does them.
RANK = {"fail": 2, "warn": 1}


def rank(r):
    return RANK.get(r.status, 0)


ZONE_WAYS = ["right", "down and right", "down", "down and left", "left", "up and left", "up", "up and right"]


def zone_edges(S, d):
    """Where a die can be at the edge of its zone: moved half the diameter eight ways, board y down, and turned about
    its centre by the largest angle that keeps every bonded pad's centre in its circle. dx, dy in mm, dr in degrees."""
    h = tol_of(d) / 2000
    cx, cy = die_centre(d.die)
    Rr = _max([0, *[_hypot2(p.x - cx, p.y - cy) for p in tol_pads(S, d)]])
    turn = 2 * math.asin(_min([1, h / (2 * Rr)])) * 180 / math.pi if Rr > 0 else 0
    um = to_number(to_fixed(h * 1000, 1))
    edges = [obj(label=f"moved {num(um)} µm {way}", dx=h * math.cos(k * math.pi / 4), dy=h * math.sin(k * math.pi / 4), dr=0)
             for k, way in enumerate(ZONE_WAYS)]
    if turn > 0:
        for g in (1, -1):
            edges.append(obj(label=f"turned {to_fixed(turn, 2)}° {'anticlockwise' if g > 0 else 'clockwise'}", dx=0, dy=0, dr=g * turn))
    return obj(turn=turn, edges=edges)


def moved_to(place, die, dx, dy, dr):
    "a die's place after moving its centre by dx, dy and turning it about its centre by dr"
    cx, cy = die_centre(die)
    c = die_to_board(place, cx, cy)
    r = _or0(place.rot) + dr
    a, b = rot(cx, cy, r)
    return obj(place, x=c[0] + dx - a, y=c[1] + dy - b, rot=r)


def zone_check(S):
    """Resolves nothing, changes nothing: S is read, never written. Returns
    { zones: [{ id, tol, turn }], least: { edge, gap } in µm over every edge, found: [{ die, at, id, label, status, value, wires }] },
    where found holds each check that is worse at an edge than at the placement drawn."""
    # Second bonds held as offsets along their lands, so moving a die can't move them. The placement drawn is checked
    # the same way, so the only difference between the two is the die.
    def hold(w):
        if is_die_to_die(w) or w.landOff is not None: return w
        e = wire_ends(S, w)
        if not e or not e.land: return w
        ax = land_axis(e.land)
        x, y = e.b[0] - e.land.x, e.b[1] - e.land.y
        return obj(w, landOff=[x * ax.ux + y * ax.uy, -x * ax.uy + y * ax.ux])
    held = [hold(w) for w in S.wires]
    orig = {id(w): S.wires[i] for i, w in enumerate(held)}

    def view(dies):
        T = type(S)(S)
        T.wires = held
        T.dies = dies
        return T
    was = {r.id: rank(r) for r in check(view(S.dies)).list}
    least, found, zones = obj(edge=INF, gap=INF), [], []
    for d in [d for d in placed_dies(S) if truthy(tol_of(d))]:
        Z = zone_edges(S, d)
        zones.append(obj(id=d.id, tol=tol_of(d), turn=Z.turn))
        for at in Z.edges:
            moved = obj(d, place=moved_to(d.place, d.die, at.dx, at.dy, at.dr))
            for r in check(view([moved if x is d else x for x in S.dies])).list:
                if (r.id == "edge" or r.id == "gap") and r.num is not None: least[r.id] = _min([least[r.id], r.num])
                if rank(r) > (was.get(r.id) or 0):
                    found.append(obj(die=d.id, at=at.label, id=r.id, label=r.label, status=r.status, value=r.value,
                                     wires=[orig.get(id(w), w) for w in r.wires]))
    return obj(zones=zones, least=least, found=found)


def rule_checks(S, rows, add, judged):
    """DRC rules beyond the first checks (wbsvg.rules). Each row passes its rule id where a limit key goes, so
    rules.decorate gives it its tier and switch, and the Checks tab its input. Every placed die is walked, and a wire
    whose far end is another die's pad is checked at both pads. Anything needing a wire diameter or a loop goes through
    judged, so wires left to the bonder are counted as not checked, never passed."""
    dies = placed_dies(S)
    many = len(dies) > 1
    if not rows: return
    fmt = lambda v, d=0: _fx(v, d)
    val = lambda id: R.value(S, id)

    def off(rule, id, label):
        if truthy(R.on(S, rule)): return False
        add(id, label, "", "off", "", [], "", rule)
        return True
    specified = [r for r in rows if not r.prof.choice and r.prof.type.d > 0]

    def corners(l):
        ax = land_axis(l)
        a, b = ax.long / 2, ax.short / 2
        return [[l.x + ax.ux * p - ax.uy * q, l.y + ax.uy * p + ax.ux * q] for p, q in ([a, b], [-a, b], [-a, -b], [a, -b])]

    def ring_dist(P, Q):
        m = INF
        for i in range(len(P)):
            for j in range(len(Q)): m = _min([m, seg_dist(P[i], P[(i + 1) % len(P)], Q[j], Q[(j + 1) % len(Q)])])
        return m

    def land_die_dist(l, d):
        if any(in_outline(d, q) for q in corners(l)) or any(point_to_land(q, l) == 0 for q in die_corners(d)): return 0
        return ring_dist(corners(l), die_corners(d))

    def pads_of(r):
        return [r.e.pad, r.e.toPad] if r.e.toPad else [r.e.pad]

    # W2: span per diameter.
    if not off("lengthPerD", "lengthd", "Wire span per diameter"):
        k = val("lengthPerD")
        bad = [r for r in specified if r.e.len * 1000 > k * r.prof.type.d]
        judged("lengthd", "Wire span per diameter", "", "warn" if bad else "ok",
               f"longest {fmt(_max([r.e.len * 1000 / r.prof.type.d for r in specified]))} × d" if specified else "", [r.w for r in bad],
               f"Straight bond to bond span over the wire's diameter. {fmt(k)} × d is {fmt(k * 25 / 1000, 1)} mm for 25 µm wire: the 100-D rule, about sag and sweep in molded packages.",
               "lengthPerD", "× d")
    # W6: separation per diameter, between wire surfaces in plan. Crossing pairs are the crossing checks' business.
    if not off("wireGapPerD", "gapd", "Wire to wire separation per diameter"):
        k, bad = val("wireGapPerD"), _Ids()
        worst = INF
        sp = [(r.e.a, r.e.b, wire_end_keys(S, r.w), r.prof.type.d) for r in specified]   # what the loop reads, read once
        for i in range(len(specified)):
            a, (aa, ab, ka, da) = specified[i], sp[i]
            for j in range(i + 1, len(specified)):
                b, (ba, bb, kb, db) = specified[j], sp[j]
                if any(x in kb for x in ka) or seg_cross(aa, ab, ba, bb): continue
                dd = _max([da, db])
                g = seg_dist(aa, ab, ba, bb) * 1000 - (da + db) / 2
                worst = _min([worst, g / dd])
                if g < k * dd:
                    bad.add(a.w)
                    bad.add(b.w)
        judged("gapd", "Wire to wire separation per diameter", "", "warn" if len(bad) else "ok",
               f"smallest {fmt(worst, 1)} × d" if worst < INF else "no pair to compare", list(bad),
               "Gap between wire surfaces in plan, over the larger diameter. Plan view ignores loop height, so it is conservative. MIL-STD-883 asks 2 × d for class S, 1 × d for class B.",
               "wireGapPerD", "× d")
    # S2: die edge clearance per diameter.
    if not off("edgeClearPerD", "edged", "Die edge clearance per diameter"):
        k = val("edgeClearPerD")
        bad = [r for r in specified if r.prof.clearance < k * r.prof.type.d]
        judged("edged", "Die edge clearance per diameter", "", "warn" if bad else "ok",
               f"lowest {fmt(_min([r.prof.clearance / r.prof.type.d for r in specified]), 1)} × d" if specified else "", [r.w for r in bad],
               "Loop height over the die edge it crosses, over the wire diameter. The standard measures past the first 5 mil (127 µm) from a ball bond; this measures at the edge.",
               "edgeClearPerD", "× d")
    # S3: highest loop.
    if not off("loopMax", "loop", "Loop height, highest"):
        lim = val("loopMax")
        bad = [r for r in specified if r.prof.peak > lim]
        judged("loop", "Loop height, highest", "", "warn" if bad else "ok",
               f"highest {fmt(_max([r.prof.peak for r in specified]))} µm" if specified else "", [r.w for r in bad],
               "Top of the loop above the board, as drawn from its type.", "loopMax", "µm")
    # S5: glob top cover. Only with a glob top.
    if not off("globCover", "globcover", "Glob top cover over loop"):
        if not truthy(R.on(S, "globTop")):
            add("globcover", "Glob top cover over loop", "", "na", "no glob top set", [], "Runs when Glob top height is on in DRC rules.", "globCover", "µm")
        else:
            top, cover = val("globTop"), val("globCover")
            bad = [r for r in specified if r.prof.peak + cover > top]
            judged("globcover", "Glob top cover over loop", "", "warn" if bad else "ok",
                   f"least {fmt(top - _max([r.prof.peak for r in specified]))} µm over a loop" if specified else "", [r.w for r in bad],
                   f"Glob top height less the highest loop top. Needs {fmt(cover)} µm under a {fmt(top)} µm glob top.", "globCover", "µm")
    # P3: largest pad side, every wired pad.
    if not off("padMax", "padmax", "Die pad opening, largest side"):
        lim, bad = val("padMax"), []
        big = 0
        for r in rows:
            for p in pads_of(r):
                s = _max([p.w, p.h]) * 1000
                big = _max([big, s])
                if s > lim + 1e-6: bad.append(r.w)
        add("padmax", "Die pad opening, largest side", "", "warn" if bad else "ok", f"largest {fmt(big)} µm", _uniq(bad),
            "A big pad bonds fine. This flags a shape that may have been read as a pad by mistake.", "padMax", "µm")
    # P2: pad opening per diameter, at both pads of a die to die wire.
    if not off("padPerD", "padd", "Die pad opening per wire diameter"):
        k, bad = val("padPerD"), []
        worst = INF
        for r in specified:
            for p in pads_of(r):
                q = _min([p.w, p.h]) * 1000 / r.prof.type.d
                worst = _min([worst, q])
                if q < k - 1e-9: bad.append(r.w)
        judged("padd", "Die pad opening per wire diameter", "", "warn" if bad else "ok", f"smallest {fmt(worst, 1)} × d" if worst < INF else "",
               _uniq(bad), f"Short side of the pad over the wire diameter: {fmt(k * 25)} µm for 25 µm wire. Europractice's table works out near 2.2 × d.",
               "padPerD", "× d")
    # P5, P6, L4: bonds sharing a pad or a land. Positions nobody set are the bonder's, so those are checked for room instead.
    ends = {}
    for r in rows:
        k = wire_end_keys(S, r.w)

        def push(key, o, r=r):
            ends.setdefault(key, []).append(obj(obj(r=r), o))
        push(k[0], obj(pos=r.e.a, set=r.w.padOff is not None, long=_max([r.e.pad.w, r.e.pad.h]), land=False))
        if r.e.land: push(k[1], obj(pos=r.e.b, set=r.w.landOff is not None, long=land_axis(r.e.land).long, land=True))
        else: push(k[1], obj(pos=r.e.b, set=r.w.toPadOff is not None, long=_max([r.e.toPad.w, r.e.toPad.h]), land=False))
    if not off("bondsPerPad", "perpad", "Bonds on one pad or land"):
        lim = val("bondsPerPad")
        over = [g for g in ends.values() if len(g) > lim]
        add("perpad", "Bonds on one pad or land", "", "warn" if over else "ok", f"most {num(_max([len(g) for g in ends.values()]))} on one",
            _uniq([x.r.w for g in over for x in g]),
            f"{len(over)} pads or lands over {fmt(lim)}. Counts wire ends, so a die to die wire counts at both pads.", "bondsPerPad", "bonds")
    for rule, id, label, onLand in (("multiPad", "multipad", "Spacing of bonds on one die pad", False),
                                    ("multiLand", "multiland", "Spacing of bonds on one land", True)):
        if off(rule, id, label): continue
        s = val(rule)
        groups = [g for g in ends.values() if len(g) > 1 and g[0].land == onLand]
        bad = []
        closest, roomed = INF, 0
        for g in groups:
            if all(x.set for x in g):
                for i in range(len(g)):
                    for j in range(i + 1, len(g)):
                        dd = _hypot2(g[i].pos[0] - g[j].pos[0], g[i].pos[1] - g[j].pos[1]) * 1000
                        closest = _min([closest, dd])
                        if dd < s - 1e-6: bad.extend([g[i].r.w, g[j].r.w])
            else:
                roomed += 1
                if (len(g) - 1) * s > g[0].long * 1000 + 1e-6: bad.extend(x.r.w for x in g)
        bits = []
        if not groups: bits.append(f"no {'land' if onLand else 'pad'} has two bonds")
        if closest < INF: bits.append(f"closest {fmt(closest)} µm apart")
        if roomed: bits.append(f"{roomed} with positions not set, room checked")
        add(id, label, "", "warn" if bad else "ok", "; ".join(bits), _uniq(bad),
            f"Centre to centre where the bond positions were set by dragging an end. Otherwise the bonder places them, and the {'land' if onLand else 'pad'}'s long side must fit them at {fmt(s)} µm.",
            rule, "µm")
    # L1, L2, L3: lands with a wire.
    landRows = [r for r in rows if r.e.land]
    lands = _uniq([r.e.land for r in landRows])
    if lands and not off("landMin", "landmin", "Land, smallest side"):
        lim = val("landMin")
        small = _Ids(l for l in lands if _min([l.w, l.h]) * 1000 < lim - 1e-6)
        add("landmin", "Land, smallest side", "", "warn" if len(small) else "ok", f"smallest {fmt(_min([_min([l.w, l.h]) * 1000 for l in lands]))} µm",
            [r.w for r in landRows if small.has(r.e.land)], "Short side of each land with a wire.", "landMin", "µm")
    if lands and not off("landPitch", "landpitch", "Land pitch"):
        lim, tight = val("landPitch"), _Ids()
        m = INF
        every = [(o, o.x, o.y) for o in S.lands]
        for l in lands:
            near, lx, ly = INF, l.x, l.y
            for o, ox, oy in every:
                if o is not l: near = _min([near, _hypot2(ox - lx, oy - ly) * 1000])
            if near < INF:
                m = _min([m, near])
                if near < lim - 1e-6: tight.add(l)
        add("landpitch", "Land pitch", "", "warn" if len(tight) else "ok", f"smallest {fmt(m)} µm" if m < INF else "one land",
            [r.w for r in landRows if tight.has(r.e.land)], "Centre to centre, from each wired land to the nearest other land.", "landPitch", "µm")
    if landRows and not off("landToDie", "landdie", "Die edge to land"):
        lim, bad = val("landToDie"), []
        worst, thickRule = INF, False
        for r in landRows:
            need, dd = _max([lim, 2 * r.e.die.place.thick]), land_die_dist(r.e.land, r.e.die) * 1000
            if need > lim: thickRule = True
            worst = _min([worst, dd - need])
            if dd < need - 1e-6: bad.append(r.w)
        closest = _min([land_die_dist(r.e.land, r.e.die) * 1000 for r in landRows])
        add("landdie", "Die edge to land", "", "warn" if bad else "ok", f"closest {fmt(closest)} µm", bad,
            f"Plan distance from the die outline to the nearest edge of each wired land, against {fmt(lim)} µm or twice the die thickness, whichever is more"
            + (". Twice the thickness governs here, and the thickness is assumed unless you set it" if thickRule else "") + ".", "landToDie", "µm")
    # D1, D2: several die. Silent with one.
    if many and not off("dieToDie", "diedie", "Die to die, side by side"):
        lim, close = val("dieToDie"), []
        m = INF
        for i in range(len(dies)):
            for j in range(i + 1, len(dies)):
                a, b = dies[i], dies[j]
                if outlines_overlap(a, b): continue
                dd = ring_dist(die_corners(a), die_corners(b)) * 1000
                m = _min([m, dd])
                if dd < lim - 1e-6: close.append(f"{a.id} and {b.id} at {fmt(dd)} µm")
        if m < INF:
            add("diedie", "Die to die, side by side", "", "warn" if close else "ok", ", ".join(close) if close else f"closest {fmt(m)} µm", [],
                "Plan distance between die outlines that do not overlap.", "dieToDie", "µm")
    if many and not off("stackStep", "step", "Stacked die step to a bonded pad"):
        lim, bad = val("stackStep"), []
        m = INF
        for r in rows:
            pads = [[r.e.die, r.e.pad]]
            if r.e.toDie: pads.append([r.e.toDie, r.e.toPad])
            for x, p in pads:
                q = die_to_board(x.place, p.x, p.y)
                for y in dies:
                    if y is x or die_base(S, y) < die_top(S, x) - 1e-6 or not outlines_overlap(x, y) or in_outline(y, q): continue
                    c = die_corners(y)
                    dd = INF
                    for i in range(4): dd = _min([dd, seg_dist(q, q, c[i], c[(i + 1) % 4]) * 1000])
                    m = _min([m, dd])
                    if dd < lim - 1e-6: bad.append(r.w)
        if m < INF:
            add("step", "Stacked die step to a bonded pad", "", "warn" if bad else "ok", f"closest {fmt(m)} µm", _uniq(bad),
                "Plan distance from a bonded pad on a lower die to the edge of a die above it. A pad covered by the upper die is a separate check.",
                "stackStep", "µm")
    # Rules with no data behind them yet. These never read as a pass.
    later = [r for r in R.not_enforced() if truthy(R.on(S, r.id))]
    if later:
        add("notenforced", "Rules not enforced yet", "DRC rules", "na", f"{len(later)} rules", [],
            " ".join(f"{r.key} {r.name}: {_s(r.why)}" for r in later))


def auto_place(S):
    "default placement: on the paddle if there is one, otherwise centred on the lands, at the rotation with the least wire"
    die = S.die
    if not die: return
    dcx, dcy = die_centre(die)
    me = active_die(S)
    sup = die_support(S, me)
    pl = placed_dies(S)
    firstDie = bool(pl) and pl[0] is me
    before = [] if firstDie else [d for d in S.dies if d.die and d is not me and d.die.placed]
    if sup:
        cx, cy = die_to_board(sup.place, *die_centre(sup.die))
        frm = sup.id
    elif before:
        # A die that isn't the first goes beside the others, clear of them.
        X, Y = [], []
        for d in before:
            for q in die_corners(d):
                X.append(q[0])
                Y.append(q[1])
        cx = _max(X) + _max([die.x1 - die.x0, die.y1 - die.y0]) / 2 + 0.5
        cy = (_min(Y) + _max(Y)) / 2
        frm = "the space beside " + ", ".join(d.id for d in before)
    elif S.existingDie:
        cx, cy, frm = S.existingDie.x, S.existingDie.y, "the die already in the board"
    elif S.paddle:
        cx, cy, frm = S.paddle.x, S.paddle.y, "the paddle"
    elif S.lands:
        X, Y = [l.x for l in S.lands], [l.y for l in S.lands]
        cx, cy = (_min(X) + _max(X)) / 2, (_min(Y) + _max(Y)) / 2
        frm = "the middle of the lands"
    else:
        cx, cy, frm = 0, 0, "the origin"

    def trial(deg):
        place = obj(S.place, rot=deg)
        ox, oy = rot(dcx, dcy, deg)
        place.x = cx - ox
        place.y = cy - oy
        tot = n = 0
        byOrd = _by_ord(S)
        for i, p in enumerate(die.pads):
            v = parse_int(p.num, 10)
            l = byOrd.get((i + 1 if math.isnan(v) else v) + (S.numberOffset or 0))
            if not l: continue
            a, b = die_to_board(place, p.x, p.y), land_bond(l, place, die, S.bond)
            tot += _hypot2(a[0] - b[0], a[1] - b[1])
            n += 1
        return obj(place=place, tot=tot, n=n)
    T = [trial(deg) for deg in (0, 90, 180, 270)]
    best = T[0]
    if any(t.n for t in T):
        for t in T:
            if t.tot < best.tot: best = t
    if firstDie and not sup and S.existingDie and S.existingDie.rot is not None: best = trial(S.existingDie.rot)
    S.place = best.place
    S.placeNote = obj(**{"from": frm, "lengths": [obj(rot=i * 90, mm=t.tot) for i, t in enumerate(T)]})
