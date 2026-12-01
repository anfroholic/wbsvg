"""KiCad reader: s-expressions into footprints and boards, in millimetres, y down, as KiCad holds them.

Each list remembers its source span, so a board can be edited by splicing and everything else stays byte-identical.

    from wbsvg import kicad
    text = open("board.kicad_pcb", encoding="utf-8", newline="").read()   # newline="": keep \\r\\n, for splicing
    board = kicad.parse_board(text)
    board.fps[0].pads[0].net              # footprints, pads and graphics as plain Obj data, with the bench's keys
    i = kicad.suggest_substrate(board)    # the footprint that looks like the bond ring, or -1
    r = kicad.lands_from([board.fps[i]], {"maxLen": 2})   # r.lands, r.paddle, r.skipped
    die = kicad.die_from_footprint(kicad.parse_footprint_file(mod_text).fps[0])

Source spans: every list from parse_sexpr is a Node, a list with .s and .e, and footprints and boards keep them as
fp.s, fp.e, board.root and board.layersSpan. Here they index the Python str, in code points, so text[n.s:n.e] is the
same text as the bench's text.slice(n.s, n.e). JavaScript counts UTF-16 code units, so the two disagree in number,
never in text, only past a character outside the Basic Multilingual Plane; none of the example boards has one.

Ports app/js/kicad.js.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import math
import re
from functools import cmp_to_key

from ._js import NAN, Obj, obj, parse_int, to_number, truthy


class Node(list):
    "an s-expression list, with its source span: text[s:e] is the list, brackets included"
    __slots__ = ("s", "e")

    def __init__(self, *a):
        super().__init__(*a)
        self.s = self.e = None


# ---- JavaScript's rules where kicad.js leans on them ----

# JavaScript's \s: what trim() strips and what \S excludes
_WS = "\t\n\x0b\x0c\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_WS_CHARS = "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
            "\u2028\u2029\u202f\u205f\u3000\ufeff"
_DOT = "[^\n\r\u2028\u2029]"           # JavaScript's . without the s flag


def _trim(s: str) -> str:
    return s.strip(_WS_CHARS)


def _str(v) -> str:
    "String(v)"
    if isinstance(v, str): return v
    if v is None: return "undefined"
    if isinstance(v, list): return ",".join("" if x is None else _str(x) for x in v)
    if isinstance(v, bool): return "true" if v else "false"
    from ._js import num
    return num(v)


_DEC = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _num(v) -> float:
    "Number(v), quick for the plain decimals KiCad writes"
    if isinstance(v, str):
        if _DEC.fullmatch(v): return float(v)
        return to_number(v)
    if isinstance(v, list): return to_number(_str(v))
    return to_number(v)


def _f(v) -> float:
    "a value used in arithmetic: undefined is NaN"
    return NAN if v is None else v


def _at(a, i):
    "a[i], undefined past the end"
    return a[i] if 0 <= i < len(a) else None


def _or0(v):
    "v || 0"
    return v if truthy(v) else 0


def _jmin(xs) -> float:
    "Math.min(...xs): NaN if any is, Infinity of nothing"
    m = math.inf
    for x in xs:
        if x != x: return NAN
        if x < m: m = x
    return m


def _jmax(xs) -> float:
    m = -math.inf
    for x in xs:
        if x != x: return NAN
        if x > m: m = x
    return m


def _div(a, b) -> float:
    "a / b as JavaScript divides"
    try: return a / b
    except ZeroDivisionError:
        return NAN if a == 0 or a != a else math.copysign(math.inf, a) * math.copysign(1, b)


# localeCompare with no options, as Node's ICU does it for ASCII: whitespace, then punctuation and symbols in this
# order, then digits, then letters with case ignored; case breaks ties, lower before upper. Other characters go
# after, by code point, which is only an approximation of ICU.
_ICU_ORDER = "\t _-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$0123456789abcdefghijklmnopqrstuvwxyz"
_ICU_RANK = {c: i for i, c in enumerate(_ICU_ORDER)}


def _locale_key(s: str):
    prim, tert = [], []
    for c in s:
        lo = c.lower() if "A" <= c <= "Z" else c
        prim.append(_ICU_RANK.get(lo, 1000 + ord(c)))
        tert.append(1 if lo != c else 0)
    return prim, tert


def locale_compare(a: str, b: str) -> int:
    "String(a).localeCompare(String(b)), for the ASCII names boards use"
    ka, kb = _locale_key(a), _locale_key(b)
    return -1 if ka < kb else 1 if ka > kb else 0


# ---- s-expressions ----

_TOK = re.compile(r'(\()|(\))|"([^"\\]*(?:\\[\s\S][^"\\]*)*)"|([^ ()\t\n\r"][^ ()\t\n\r]*)|(")')
_ESC = re.compile(r"\\([\s\S])")


def _unescape(m):
    e = m.group(1)
    return "\n" if e == "n" else "\t" if e == "t" else e


def parse_sexpr(text: str) -> Node:
    "the first whole list in text, as nested Nodes of strings; a quoted string loses its quotes and escapes"
    stack = []
    cur = root = None
    for m in _TOK.finditer(text):
        g = m.lastindex
        if g == 1:                                   # (
            node = Node()
            node.s = m.start()
            if cur is not None: cur.append(node)
            stack.append(cur)
            cur = node
        elif g == 2:                                 # )
            if cur is None: raise ValueError("This file is not a complete KiCad s-expression.")
            cur.e = m.end()
            if stack[-1] is None: root = cur
            cur = stack.pop()
            if cur is None: break
        elif g == 3:                                 # "
            if cur is not None:
                s = m.group(3)
                cur.append(_ESC.sub(_unescape, s) if "\\" in s else s)
        elif g == 4:
            if cur is not None: cur.append(m.group(4))
        else:
            raise ValueError("Unterminated string in KiCad file.")
    if root is None: raise ValueError("This file is not a complete KiCad s-expression.")
    return root


def kid(n, k):
    "the first child list of n headed k, or None"
    for i in range(1, len(n)):
        x = n[i]
        if isinstance(x, list) and x and x[0] == k: return x
    return None


def kids(n, k):
    "every child list of n headed k"
    return [x for x in n[1:] if isinstance(x, list) and x and x[0] == k]


def nums(n):
    return [_num(v) for v in n[1:]] if n is not None else []


def rad(d):
    return d * math.pi / 180


def rot(x, y, d):
    "KiCad's rotation: an angle a maps (x, y) to (x cos a + y sin a, -x sin a + y cos a)."
    if not truthy(d): return [x, y]
    c, s = math.cos(rad(d)), math.sin(rad(d))
    return [x * c + y * s, -x * s + y * c]


def _norm(v):
    while v < 0: v += 2 * math.pi
    while v >= 2 * math.pi: v -= 2 * math.pi
    return v


def arc_pts(a, m, b):
    "an arc through three points, as a polyline: x, y, x, y, ..."
    ax, ay, bx, by, cx, cy = (_f(_at(a, 0)), _f(_at(a, 1)), _f(_at(m, 0)), _f(_at(m, 1)), _f(_at(b, 0)), _f(_at(b, 1)))
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9: return [ax, ay, cx, cy]
    ux = _div((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by), d)
    uy = _div((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax), d)
    r = math.hypot(ax - ux, ay - uy)
    t0, t1, t2 = math.atan2(ay - uy, ax - ux), math.atan2(by - uy, bx - ux), math.atan2(cy - uy, cx - ux)
    ccw = _norm(t1 - t0) < _norm(t2 - t0)
    sweep = _norm(t2 - t0) if ccw else -_norm(t0 - t2)
    if sweep != sweep: return []                     # Math.max(4, NaN) is NaN: no points
    N = max(4, math.ceil(abs(sweep) / 0.2))
    out = []
    for i in range(N + 1):
        t = t0 + sweep * i / N
        out.append(ux + r * math.cos(t))
        out.append(uy + r * math.sin(t))
    return out


def poly_pts(pts_node):
    out = []
    for k in pts_node[1:]:
        if not isinstance(k, list): continue
        h = _at(k, 0)
        if h == "xy":
            out.append(_num(_at(k, 1)))
            out.append(_num(_at(k, 2)))
        elif h == "arc":
            out.extend(arc_pts(nums(kid(k, "start")), nums(kid(k, "mid")), nums(kid(k, "end"))))
    return out


_PREFIX = re.compile(r"^(fp|gr)_")


def _hide_yes(n):
    h = kid(n, "hide")
    return h is not None and _at(h, 1) == "yes"


def graphic(n):
    "one drawn shape, fp_ or gr_: a line, a poly (rects and circles too) or a text, or None"
    type_ = _PREFIX.sub("", n[0], count=1)
    layer_n = kid(n, "layer")
    layer = _at(layer_n, 1) if layer_n is not None else None
    stroke_n = kid(n, "stroke")
    if stroke_n is not None and kid(stroke_n, "width") is not None: w = _num(_at(kid(stroke_n, "width"), 1))
    elif kid(n, "width") is not None: w = _num(_at(kid(n, "width"), 1))
    else: w = 0
    fill_n = kid(n, "fill")
    fill = fill_n is not None and _at(fill_n, 1) != "no" and _at(fill_n, 1) != "none"

    def P(k): return nums(kid(n, k))
    if type_ == "line": return obj(kind="line", layer=layer, w=w, pts=[*P("start"), *P("end")])
    if type_ == "rect":
        a, b = P("start"), P("end")
        a0, a1, b0, b1 = _at(a, 0), _at(a, 1), _at(b, 0), _at(b, 1)
        return obj(kind="poly", layer=layer, w=w, fill=fill, rect=True, pts=[a0, a1, b0, a1, b0, b1, a0, b1])
    if type_ == "arc": return obj(kind="line", layer=layer, w=w, pts=arc_pts(P("start"), P("mid"), P("end")))
    if type_ == "circle":
        c, e = P("center"), P("end")
        c0, c1 = _f(_at(c, 0)), _f(_at(c, 1))
        r = math.hypot(_f(_at(e, 0)) - c0, _f(_at(e, 1)) - c1)
        pts = []
        for i in range(48):
            pts.append(c0 + r * math.cos(i * math.pi / 24))
            pts.append(c1 + r * math.sin(i * math.pi / 24))
        return obj(kind="poly", layer=layer, w=w, fill=fill, pts=pts, circle=[_at(c, 0), _at(c, 1), r])
    if type_ == "poly": return obj(kind="poly", layer=layer, w=w, fill=fill if fill_n is not None else True, pts=poly_pts(kid(n, "pts")))
    if type_ == "text":
        at = nums(kid(n, "at"))
        eff = kid(n, "effects")
        font = kid(eff, "font") if eff is not None else None
        size = kid(font, "size") if font is not None else None
        if _hide_yes(n) or "hide" in n: hide = True
        else: hide = None if eff is None else _hide_yes(eff)     # JavaScript's `eff && ...`: null with no effects
        just = kid(eff, "justify") if eff is not None else None
        return obj(kind="text", layer=layer, x=_at(at, 0), y=_at(at, 1), rot=_or0(_at(at, 2)),
                   s=_at(n, 1 if n[0] == "gr_text" else 2), size=_num(_at(size, 1)) if size is not None else 1,
                   hide=hide, mirror=bool(just is not None and "mirror" in just))
    return None


def transformed(g, ox, oy, a):
    "g turned by a and moved to (ox, oy)"
    if g.kind == "text":
        x, y = rot(_f(g.x), _f(g.y), a)
        return obj(g, x=x + ox, y=y + oy)
    p = g.pts
    pts = [None] * len(p)
    for i in range(0, len(p), 2):
        x, y = rot(_f(p[i]), _f(_at(p, i + 1)), a)
        pts[i] = x + ox
        if i + 1 < len(p): pts[i + 1] = y + oy
    out = obj(g, pts=pts)
    if g.circle:
        x, y = rot(_f(g.circle[0]), _f(g.circle[1]), a)
        out.circle = [x + ox, y + oy, g.circle[2]]
    return out


_FP_GFX = re.compile(r"fp_(line|rect|arc|circle|poly)")


def parse_footprint(n, kind_hint=None):
    "a footprint list, from a board or a .kicad_mod, with its pads and shapes placed on the board"
    at = nums(kid(n, "at"))
    lib = _at(n, 1)
    layer_n = kid(n, "layer")
    fp = obj(lib=lib, name=_str(lib).split(":")[-1], x=_or0(_at(at, 0)), y=_or0(_at(at, 1)), rot=_or0(_at(at, 2)),
             layer=_at(layer_n, 1) if layer_n is not None else "F.Cu", props=Obj(), attrs=[], pads=[], gfxLocal=[],
             gfx=[], images=[], s=getattr(n, "s", None), e=getattr(n, "e", None), model=None)
    if kid(n, "attr") is not None: fp.attrs = kid(n, "attr")[1:]
    props = fp.props
    for i in range(1, len(n)):
        k = n[i]
        if not isinstance(k, list): continue
        head = _at(k, 0)
        if head == "property":
            key = _at(k, 1)
            props[key if isinstance(key, str) else _str(key)] = _at(k, 2)
            if (key == "Reference" or key == "Value") and kid(k, "at") is not None:
                hide = _hide_yes(k)
                g = graphic(["fp_text", "user", _at(k, 2), *k[3:]])
                if g and not hide and key == "Reference":
                    g.hide = False
                    fp.gfxLocal.append(g)
        elif head == "fp_text":
            g = graphic(k)
            if g:
                g.isRef = _at(k, 1) == "reference"
                fp.gfxLocal.append(g)
                if _at(k, 1) == "reference": props.Reference = _at(k, 2)
                if _at(k, 1) == "value": props.Value = _at(k, 2)
        elif isinstance(head, str) and _FP_GFX.fullmatch(head):
            g = graphic(k)
            if g: fp.gfxLocal.append(g)
        elif head == "pad":
            pat, size, lay = nums(kid(k, "at")), nums(kid(k, "size")), kid(k, "layers")
            net_n, pf = kid(k, "net"), kid(k, "pinfunction")
            rr_n, fab = kid(k, "roundrect_rratio"), kid(k, "property")
            drill = kid(k, "drill")
            prims = kid(k, "primitives")
            # (net 3 "name") before KiCad 10, (net "name") after
            net = _str(net_n[-1]) if net_n is not None else None
            fp.pads.append(obj(
                num=_at(k, 1), type=_at(k, 2), shape=_at(k, 3), lx=_or0(_at(pat, 0)), ly=_or0(_at(pat, 1)),
                rot=_or0(_at(pat, 2)), w=_or0(_at(size, 0)), h=_at(size, 0) if len(size) < 2 else size[1],
                layers=lay[1:] if lay is not None else [], net=net if truthy(net) else None,
                pinfunction=_at(pf, 1) if pf is not None else None,
                rr=_num(_at(rr_n, 1)) if rr_n is not None else 0.25,
                drill=_num(_at(drill, 1)) if drill is not None else 0,
                fab=_str(_at(fab, 1)) if fab is not None else None,     # KiCad's fabrication property, e.g. pad_prop_fiducial_glob
                # a custom pad's copper beyond its anchor: shapes in the pad's own frame
                prims=[g for g in (graphic(x) for x in prims[1:] if isinstance(x, list)) if g] if prims is not None else []))
        elif head == "image":
            iat, data = nums(kid(k, "at")), kid(k, "data")
            if data is not None:
                sc, ly = kid(k, "scale"), kid(k, "layer")
                fp.images.append(obj(x=_or0(_at(iat, 0)), y=_or0(_at(iat, 1)), scale=_num(_at(sc, 1)) if sc is not None else 1,
                                     layer=_at(ly, 1) if ly is not None else None,
                                     b64="".join("" if x is None else _str(x) for x in data[1:])))
        elif head == "model" and not truthy(fp.model): fp.model = _at(k, 1)
    fp.ref = props.Reference if truthy(props.Reference) else ""
    fp.value = props.Value if truthy(props.Value) else ""
    fp.wbKind = props.wb_kind if truthy(props.wb_kind) else None
    fp.gfx = [transformed(g, fp.x, fp.y, fp.rot) for g in fp.gfxLocal]
    for p in fp.pads:
        x, y = rot(p.lx, p.ly, fp.rot)
        p.x = x + fp.x
        p.y = y + fp.y
        p.gfx = [transformed(g, p.x, p.y, p.rot) for g in p.prims]
        # A .kicad_pcb stores pad angles with the footprint's rotation already in them; a .kicad_mod has rotation 0.
    return fp


_GR = re.compile(r"gr_(line|rect|arc|circle|poly|text)")


def parse_board(text: str) -> Obj:
    "a .kicad_pcb: its footprints, its board graphics, tracks, vias and zone fills, layers and properties"
    root = parse_sexpr(text)
    if root[0] != "kicad_pcb": raise ValueError('This is not a .kicad_pcb: it starts with "' + _str(root[0]) + '".')
    ver = kid(root, "version")
    b = obj(kind="board", version=_at(ver, 1) if ver is not None else "", fps=[], gfx=[], layers=[], props=Obj(),
            root=obj(s=root.s, e=root.e))
    layers_n = kid(root, "layers")
    if layers_n is not None:
        for l in layers_n[1:]:
            if isinstance(l, list):
                al = _at(l, 3)
                b.layers.append(obj(id=_num(_at(l, 0)), name=_at(l, 1), type=_at(l, 2), alias=al if truthy(al) else None))
    b.layersSpan = obj(s=layers_n.s, e=layers_n.e) if layers_n is not None else None
    for i in range(1, len(root)):
        k = root[i]
        if not isinstance(k, list): continue
        h = _at(k, 0)
        if h == "footprint" or h == "module": b.fps.append(parse_footprint(k))
        elif h == "property":
            key = _at(k, 1)
            b.props[key if isinstance(key, str) else _str(key)] = _at(k, 2)
        elif isinstance(h, str) and _GR.fullmatch(h):
            g = graphic(k)
            if g: b.gfx.append(g)
        elif h == "segment":
            b.gfx.append(obj(kind="line", layer=_at(kid(k, "layer"), 1), w=_num(_at(kid(k, "width"), 1)),
                             pts=[*nums(kid(k, "start")), *nums(kid(k, "end"))]))
        elif h == "arc":
            b.gfx.append(obj(kind="line", layer=_at(kid(k, "layer"), 1), w=_num(_at(kid(k, "width"), 1)),
                             pts=arc_pts(nums(kid(k, "start")), nums(kid(k, "mid")), nums(kid(k, "end")))))
        elif h == "via":
            a, s = nums(kid(k, "at")), _num(_at(kid(k, "size"), 1))
            b.gfx.append(obj(kind="via", x=_at(a, 0), y=_at(a, 1), d=s, layer="*"))
        elif h == "zone":
            for f in kids(k, "filled_polygon"):
                b.gfx.append(obj(kind="poly", layer=_at(kid(f, "layer"), 1), w=0, fill=True, pts=poly_pts(kid(f, "pts")), zone=True))
    return b


def parse_footprint_file(text: str) -> Obj:
    "a .kicad_mod, as a board of one footprint at the origin"
    root = parse_sexpr(text)
    if root[0] != "footprint" and root[0] != "module":
        raise ValueError('This is not a .kicad_mod: it starts with "' + _str(root[0]) + '".')
    fp = parse_footprint(root)
    fp.x = fp.y = fp.rot = 0
    return obj(kind="footprint", fps=[fp], gfx=[], layers=[], props=Obj())


# ---- what a substrate is: bond targets on the front copper ----

def is_front_copper(p):
    return any(l == "F.Cu" or l == "*.Cu" or l == "F&B.Cu" for l in p.layers)


_TAIL_DIGITS = re.compile(r"([0-9]+)\Z")   # JavaScript's \d is ASCII, and its $ is the very end
_ALL_DIGITS = re.compile(r"([0-9]+)\Z")


def _skip_kind(fp):
    return fp.wbKind in ("die", "wire", "type_library", "fiducial")


def lands_from(fps, opts):
    "the bond lands among fps' pads, the paddle the die sits on, and how many pads weren't on front copper"
    max_len = opts["maxLen"]
    lands = []
    paddle, skipped = None, 0
    candidates = []
    for fp in fps:
        if _skip_kind(fp): continue
        for p in fp.pads:
            if truthy(p.fab) and p.fab.startswith("pad_prop_fiducial"): continue   # a fiducial is for cameras, never a bond target
            if p.type == "smd" or p.type == "connect":
                if is_front_copper(p): candidates.append((fp, p))
                else: skipped += 1
    # The biggest pad, when it is much bigger than a land could be, is the paddle the die sits on.
    best = None
    for c in candidates:
        if best is None or c[1].w * _f(c[1].h) > best[1].w * _f(best[1].h): best = c
    for c in candidates:
        fp, p = c
        long_side = _jmax([p.w, _f(p.h)])
        if long_side > max_len:
            if c is best: paddle = obj(x=p.x, y=p.y, w=p.w, h=p.h, rot=p.rot, shape=p.shape, rr=p.rr, ref=fp.ref, num=p.num)
            continue
        if not truthy(p.num): continue
        lands.append(obj(ref=fp.ref, num=p.num, x=p.x, y=p.y, w=p.w, h=p.h, rot=p.rot, shape=p.shape, rr=p.rr, net=p.net))
    # Numbers must identify a land. Discrete land footprints all have pad "1", so their reference number is used instead.
    seen, dup = set(), False
    for l in lands:
        if l.num in seen:
            dup = True
            break
        seen.add(l.num)
    for l in lands:
        l.id = (_str(l.ref) + "." + _str(l.num)) if dup else l.num
        m = _TAIL_DIGITS.search(_str(l.ref)) if dup else _ALL_DIGITS.fullmatch(_str(l.num))
        l.ord = float(m.group(1)) if m else None

    def cmp(a, b):
        d = (1e9 if a.ord is None else a.ord) - (1e9 if b.ord is None else b.ord)
        if d: return -1 if d < 0 else 1
        return locale_compare(_str(a.id), _str(b.id))
    lands.sort(key=cmp_to_key(cmp))
    return obj(lands=lands, paddle=paddle, skipped=skipped)


# ---- copper marks: what a bonder's camera can find the board by ----
# Small filled shapes on front copper in the substrate footprint, and its pads that aren't lands: KiCad fiducial pads
# and unnumbered ones. Bonder makers ask for board fiducials on copper, because copper is the layer the lands are
# etched in, so its marks are registered to the lands. Each is named like a land, by its footprint: U102.F1, U102.F2,
# in file order, shapes first. A plus starts as an align fiducial, and so does a KiCad fiducial pad; the rest start
# unused. Only marks within `near` (a box in mm, around the lands) count, so a whole board doesn't bring every logo.

MARK_MIN, MARK_MAX = 0.05, 1.5


def shoelace(pts):
    a, n = 0, len(pts)
    for i in range(0, n, 2):
        j = (i + 2) % n
        a += pts[i] * pts[j + 1] - pts[j] * pts[i + 1]
    return abs(a) / 2


def is_cross(pts, w, h):
    "A plus: twelve corners, each edge square to the next, about as wide as tall, and filling about half its box."
    if len(pts) != 24 or abs(w - h) > 0.15 * _jmax([w, h]): return False
    for i in range(0, 24, 2):
        a = (pts[(i + 2) % 24] - pts[i], pts[(i + 3) % 24] - pts[i + 1])
        b = (pts[(i + 4) % 24] - pts[(i + 2) % 24], pts[(i + 5) % 24] - pts[(i + 3) % 24])
        if abs(a[0] * b[0] + a[1] * b[1]) > 1e-6 * math.hypot(*a) * math.hypot(*b) + 1e-12: return False
    r = _div(shoelace(pts), w * h)
    return 0.3 < r < 0.8


_REF_BAD = re.compile(r"[*?]|REF")


def marks_from(fps, near=None):
    "copper marks in fps near the box [x0, y0, x1, y1], each with an id, a shape and the role its shape suggests"
    out, ids = [], set()
    for fp in fps:
        if truthy(fp.wbKind): continue
        ref = fp.ref if truthy(fp.ref) and not _REF_BAD.search(fp.ref) else "L"
        k = 0

        def add(m, pts):
            nonlocal k
            X, Y = pts[0::2], pts[1::2]
            x0, y0, x1, y1 = _jmin(X), _jmin(Y), _jmax(X), _jmax(Y)
            w, h = x1 - x0, y1 - y0
            if _jmax([w, h]) < MARK_MIN or _jmax([w, h]) > MARK_MAX: return
            k += 1   # counted before the distance test, so a name doesn't move when the lands change and a far mark drops out
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if near is not None and (cx < near[0] or cy < near[1] or cx > near[2] or cy > near[3]): return
            id_ = f"{ref}.F{k}"
            while id_ in ids: id_ += "'"
            ids.add(id_)
            shape = "dot" if m.circle else "cross" if is_cross(pts, w, h) else "square" if m.rect else "mark"
            m.update(id=id_, ref=ref, pts=pts, cx=cx, cy=cy, w=w, h=h, box=[x0, y0, x1, y1], shape=shape, fp=fp,
                     auto="align" if shape == "cross" or truthy(m.fab) else "off")
            out.append(m)

        for g in fp.gfx:
            if g.layer != "F.Cu" or g.kind != "poly" or not truthy(g.fill) or len(g.pts) < 6: continue
            add(obj(**{"from": "copper"}, circle=list(g.circle)) if g.circle else obj(**{"from": "copper"}, rect=bool(g.rect)), g.pts)
        for p in fp.pads:
            if not is_front_copper(p) or (p.type != "smd" and p.type != "connect"): continue
            fab = bool(truthy(p.fab) and p.fab.startswith("pad_prop_fiducial"))
            if truthy(p.num) and not fab: continue
            hw, hh = p.w / 2, _f(p.h) / 2
            frm = "fiducial pad" if fab else "pad"
            if p.shape == "circle" or (p.shape == "oval" and abs(p.w - _f(p.h)) < 1e-9):
                pts = []
                for i in range(48):
                    pts.append(p.x + hw * math.cos(i * math.pi / 24))
                    pts.append(p.y + hw * math.sin(i * math.pi / 24))
                add(obj(**{"from": frm}, fab=fab, circle=[p.x, p.y, hw]), pts)
            else:
                pts = []
                for a, b in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
                    x, y = rot(a, b, p.rot)
                    pts += [p.x + x, p.y + y]
                add(obj(**{"from": frm}, fab=fab, rect=True), pts)
    return out


_FAB_FID = re.compile(r"pad_prop_fiducial")
_NAMED_FID = re.compile(r"fiducial", re.I | re.A)


def fiducial_footprints(board, skip=None):
    """What a board's own footprints say about fiducials: the bench's wb_kind fiducial, a pad KiCad marks as one, or
    failing those a footprint named like one, which is more often a mark for people, such as a pin 1 hole, so it's only
    an orient mark."""
    out = []
    for fp in board.fps:
        if skip and skip(fp): continue
        if truthy(fp.wbKind) and fp.wbKind != "fiducial": continue
        fab = next((p for p in fp.pads if truthy(p.fab) and _FAB_FID.match(p.fab)), None)
        named = bool(_NAMED_FID.search(_str(fp.name)))
        if fp.wbKind != "fiducial" and not fab and not named: continue
        pad = fab or (fp.pads[0] if fp.pads else None)
        if not pad: continue
        if fp.wbKind == "fiducial":
            role = fp.props.wb_role if truthy(fp.props.wb_role) else "align"
            datum = fp.props.wb_datum if truthy(fp.props.wb_datum) else None
        else: role, datum = ("align" if fab else "orient"), None
        out.append(obj(fp=fp, pad=pad, role=role, datum=datum))
    return out


_WB_FID = re.compile(r"wb_fiducial_(" + _DOT + r"+)\Z")
_WB_DATUM = re.compile(r"wb_datum_(" + _DOT + r"+)\Z")


def _js_keys(d):
    "Object.keys order: integer-like keys first, ascending, then the rest in insertion order"
    ints = [k for k in d if isinstance(k, str) and re.fullmatch(r"0|[1-9][0-9]*", k) and int(k) < 2 ** 32 - 1]
    if not ints: return list(d)
    iset = set(ints)
    return sorted(ints, key=int) + [k for k in d if k not in iset]


def mark_roles(board):
    "Roles the bench wrote for copper marks: wb_fiducial_<mark> = align, orient or off, on any footprint (WBLIB, or a board rebuilt from a .wb.svg)."
    out = Obj()
    for fp in board.fps:
        for k in _js_keys(fp.props):
            m, v = _WB_FID.match(k), _trim(_str(fp.props[k]))
            if m and v in ("align", "orient", "off"): out[m.group(1)] = v
    return out


def mark_datums(board):
    "Datum letters the bench wrote for copper marks: wb_datum_<mark> = B or C. None when there are none, so the default pair is used."
    out = Obj()
    for fp in board.fps:
        for k in _js_keys(fp.props):
            m, v = _WB_DATUM.match(k), _trim(_str(fp.props[k]))
            if m and v in ("B", "C"): out[v] = m.group(1)
    return out if out else None


_SUBSTRATE = re.compile(r"pad" + _DOT + r"?ring|cob|bond|substrate", re.I | re.A)


def suggest_substrate(board):
    "the index of the footprint that looks most like the bond ring, or -1: use the whole board"
    best, score = -1, 0
    for i, fp in enumerate(board.fps):
        if truthy(fp.wbKind): continue
        n = sum(1 for p in fp.pads if (p.type == "smd" or p.type == "connect") and is_front_copper(p))
        s = n + (1000 if _SUBSTRATE.search(_str(fp.lib)) else 0)
        if n >= 4 and s > score: score, best = s, i
    return best  # -1: use the whole board


# ---- a footprint read as a die ----

def side_local(x, y, o):
    d = {"B": o.y1 - y, "R": o.x1 - x, "T": y - o.y0, "L": x - o.x0}
    k = "B"
    for s in "RTL":
        if d[s] < d[k]: k = s
    return k


def _bbox(g):
    X, Y = g.pts[0::2], g.pts[1::2]
    X = [_f(v) for v in X]
    Y = [_f(v) for v in Y]
    return obj(x0=_jmin(X), y0=_jmin(Y), x1=_jmax(X), y1=_jmax(Y))


_LABEL = re.compile(r"[^" + _WS + r"]+(?: |\Z)")
_FAB_OUTLINE = ("F.Fab", "F.CrtYd", "Edge.Cuts", "Dwgs.User")


def die_from_footprint(fp):
    "a die from a footprint: its pads in the footprint's own frame, its outline, and notes on what was guessed"
    notes, rects = [], [g for g in fp.gfxLocal if g.kind == "poly" and truthy(g.rect)]

    # Mechanical pads as this app writes them: a filled Fab rectangle with a Fab text holding "number net" over it.
    texts = [g for g in fp.gfxLocal if g.kind == "text" and g.layer == "F.Fab"]
    filled = [g for g in rects if truthy(g.fill) and g.layer == "F.Fab"]
    mech = []
    for g in filled:
        b = _bbox(g)
        t = next((t for t in texts if _f(t.x) >= b.x0 and _f(t.x) <= b.x1 and _f(t.y) >= b.y0 and _f(t.y) <= b.y1
                  and _LABEL.match(_str(t.s))), None)
        mech.append(obj(b=b, label=t.s if t else None))
    pads = []
    for p in fp.pads:
        if p.type == "np_thru_hole" or not truthy(p.num): continue
        swap = abs(math.fmod(p.rot, 180)) == 90
        net = p.pinfunction if truthy(p.pinfunction) else p.net if truthy(p.net) else None
        pads.append(obj(num=p.num, x=p.lx, y=p.ly, w=p.h if swap else p.w, h=p.w if swap else p.h, net=net, shape=p.shape,
                        copper=any(_str(l).endswith("Cu") for l in p.layers)))
    if not pads and mech:
        auto = 1
        for m in mech:
            num, *rest = (m.label if truthy(m.label) else "").split(" ")
            rest = " ".join(rest)
            pads.append(obj(num=num if num else str(auto), x=(m.b.x0 + m.b.x1) / 2, y=(m.b.y0 + m.b.y1) / 2,
                            w=m.b.x1 - m.b.x0, h=m.b.y1 - m.b.y0, net=rest if rest else None))
            auto += 1
        if any(not m.label for m in mech): notes.append("Some Fab pads have no number text, so they were numbered in file order.")

    def pnum(p):
        v = parse_int(_str(p.num))
        return v if truthy(v) else 0
    pads.sort(key=pnum)

    # Outline: the largest unfilled rectangle on Fab or courtyard; otherwise the extent of those layers; otherwise the pads.
    out, outline_from = None, ""
    candidates = [_bbox(g) for g in rects if not truthy(g.fill) and g.layer in _FAB_OUTLINE]
    candidates.sort(key=cmp_to_key(lambda a, b: _sign((b.x1 - b.x0) * (b.y1 - b.y0) - (a.x1 - a.x0) * (a.y1 - a.y0))))
    if candidates: out, outline_from = candidates[0], "a rectangle in the footprint"
    if not out:
        lines = [g for g in fp.gfxLocal if g.kind != "text" and (g.layer == "F.Fab" or g.layer == "F.CrtYd")]
        if lines:
            bs = [_bbox(g) for g in lines]
            out = obj(x0=_jmin(b.x0 for b in bs), y0=_jmin(b.y0 for b in bs), x1=_jmax(b.x1 for b in bs), y1=_jmax(b.y1 for b in bs))
            outline_from = "the extent of its Fab and courtyard lines"
    if not out and pads:
        m = 0.1
        out = obj(x0=_jmin(p.x - _f(p.w) / 2 for p in pads) - m, y0=_jmin(p.y - _f(p.h) / 2 for p in pads) - m,
                  x1=_jmax(p.x + _f(p.w) / 2 for p in pads) + m, y1=_jmax(p.y + _f(p.h) / 2 for p in pads) + m)
        outline_from = "the pads plus 0.1 mm, because it has no outline"
        notes.append("The footprint has no die outline, so the size is a guess from the pads.")
    if not out: out = obj(x0=-1, y0=-1, x1=1, y1=1)
    for p in pads:
        p.side = side_local(p.x, p.y, out)
        p.key = "n" + _str(p.num)
    counts = obj(B=0, R=0, T=0, L=0)
    for p in pads: counts[p.side] += 1
    if any(p.copper for p in pads): notes.append("Its pads are on copper, so they would plot as substrate copper if this die is placed in a board for fabrication.")
    copperless = [g for g in fp.gfxLocal if not (g.kind == "poly" and truthy(g.fill) and g.layer == "F.Fab")
                  and not (g.kind == "text" and g.layer == "F.Fab")]
    return obj(source="footprint", name=fp.name, ref=fp.ref, x0=out.x0, y0=out.y0, x1=out.x1, y1=out.y1, pads=pads,
               gfx=copperless, images=fp.images,
               info=obj(outlineFrom=outline_from, notes=notes, counts=counts, netsFound=sum(1 for p in pads if truthy(p.net))))


def _sign(d):
    return -1 if d < 0 else 1 if d > 0 else 0


# ---- things a board may already say about wires and types ----

def board_wires(board):
    "the wires a bonded board carries, as wb_kind wire footprints, in bond order"
    out = []
    for fp in board.fps:
        if fp.wbKind != "wire": continue
        line = next((g for g in fp.gfxLocal if g.kind == "line"), None)
        pr = fp.props
        seq = _num(pr.wb_seq) if truthy(pr.wb_seq) else None
        ln = None
        if line:
            q = line.pts
            ln = obj(x=fp.x, y=fp.y, dx=_f(_at(q, 2)) - _f(_at(q, 0)), dy=_f(_at(q, 3)) - _f(_at(q, 1)), w=line.w)
        out.append(obj(ref=fp.ref, **{"from": pr.wb_from}, to=pr.wb_to, toKind=pr.wb_to_kind if truthy(pr.wb_to_kind) else None,
                       type=pr.wb_type if truthy(pr.wb_type) else pr.wb_profile if truthy(pr.wb_profile) else None,
                       seq=seq, net=pr.wb_net if truthy(pr.wb_net) else None, line=ln))
    out.sort(key=lambda w: w.seq if truthy(w.seq) else 0)
    return out


_WB_TYPE = re.compile(r"wb_type_(" + _DOT + r"+)\Z")
_WB_PROFILE = re.compile(r"wb_profile_([0-9]+)_name\Z")
_SPLIT_WS = re.compile(r"[" + _WS + r"]+")
_RESERVED = re.compile(r"(undefined|generic)\Z", re.I | re.A)


def board_types(board):
    "the wire types a board's library footprint, or its older flat properties, define"
    out = []
    lib = next((fp for fp in board.fps if fp.wbKind == "type_library" or fp.ref == "WBLIB"), None)
    if lib:
        for k in _js_keys(lib.props):
            m = _WB_TYPE.match(k)
            if not m: continue
            t = _SPLIT_WS.split(_trim(_str(lib.props[k])))
            if len(t) >= 5:
                out.append(obj(name=m.group(1), style=t[0], material=t[1], d=_num(t[2]), dir=t[3], moves=" ".join(t[4:]),
                               interp="spline", family="custom", fromBoard=True))
    # The older example form: flat board properties, wb_profile_<i>_<field>.
    idx = {}
    for k in _js_keys(board.props):
        m = _WB_PROFILE.match(k)
        if m: idx[m.group(1)] = True
    for i in sorted(idx):
        def f(k): return board.props.get(f"wb_profile_{i}_{k}")
        d = _num(f("d"))
        out.append(obj(name=f("name"), style=f("style") or "ball-wedge", material=f("material") or "Au", d=d if truthy(d) else 25,
                       dir=f("dir") or "forward", moves=f("moves") or "180/0", interp="polyline" if f("interp") == "polyline" else "spline",
                       family="custom", fromBoard=True))
    # UNDEFINED and GENERIC are reserved: whatever a board's library says about them, they never gain a diameter or a loop.
    return [t for t in out if not _RESERVED.match(_str(t.name))]


def drawn_lines(fps):
    "Lines drawn on Cmts.User inside the substrate footprint: some COBs carry placeholder wires there."
    out = []
    for fp in fps:
        for g in fp.gfx:
            if g.kind == "line" and g.layer == "Cmts.User" and len(g.pts) == 4: out.append(g.pts)
    return out
