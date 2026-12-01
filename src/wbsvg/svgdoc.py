"""Reading a .wb.svg back in, as the Wire Bond Bench does to open one.

parse() reads what the file says, by wb:kind, into plain data in um. to_kicad() writes that as a KiCad board in the
form the bench already round-trips: the lands as a footprint, each die as a footprint with wb_kind die, each wire as a
wb_kind wire footprint, fiducials and parts as footprints, and the board picture as graphics on its own layers. From
there it opens as any board the bench wrote, so a reopened file can be edited and exported again.
Coordinates carry straight over: 1 um in the file is 0.001 mm on the board, from the same corner.

    doc = parse(text)            # Obj: design, seal, rules, outline, picture, marks, fids, parts, lands, paddle, dies, ...
    board = to_kicad(doc)        # the .kicad_pcb text, byte for byte as the bench writes it
    looks(text)                  # does this text look like a wirebond.svg, before anything is changed?

The bench reads the file with the browser's DOMParser; this reads it with xml.etree, keeping each element's parent
and the namespace prefixes in scope, so attributes are found as the DOM finds them. Ports app/js/wbsvg.js (named
svgdoc here, as wbsvg is the package).

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET

from . import seal
from ._js import Obj, obj, to_fixed, num as _num_str, js_round, to_number, parse_int, truthy
from .brand import BRAND

NS = "urn:wbsvg:0.2"
INKSCAPE = "http://www.inkscape.org/namespaces/inkscape"
XLINK = "http://www.w3.org/1999/xlink"
XMLNS = "http://www.w3.org/XML/1998/namespace"
NAN = float("nan")
INF = float("inf")

# JavaScript's \s, and its . (anything but a line terminator), for the regular expressions below
_WS = "\t\n\x0b\x0c\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _jre(p: str):
    "a JavaScript regular expression (no flags) as Python's: \\s, \\S, . and $ as JavaScript means them, \\d and \\b ASCII"
    out, i, cls = [], 0, False
    while i < len(p):
        c = p[i]
        if c == "\\" and i + 1 < len(p):
            d = p[i + 1]
            if d == "s": out.append(_WS if cls else "[" + _WS + "]")
            elif d == "S": out.append("[^" + _WS + "]")
            else: out.append(c + d)
            i += 2
            continue
        if cls:
            if c == "]": cls = False
        elif c == "[": cls = True
        elif c == ".": c = "[^\n\r\u2028\u2029]"
        elif c == "$": c = r"\Z"
        out.append(c)
        i += 1
    return re.compile("".join(out), re.ASCII)


def _str(v) -> str:
    "String(v)"
    if v is None: return "null"
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, (int, float)): return _num_str(v)
    return str(v)


def _plus(v) -> float:
    "unary +, where null is 0"
    return 0.0 if v is None else to_number(v)


def _jmin(*xs) -> float:
    "Math.min: Infinity of nothing, NaN if any is"
    if any(isinstance(x, float) and math.isnan(x) for x in xs): return NAN
    return min(xs) if xs else INF


def _jmax(*xs) -> float:
    "Math.max: -Infinity of nothing, NaN if any is"
    if any(isinstance(x, float) and math.isnan(x) for x in xs): return NAN
    return max(xs) if xs else -INF


def q(s) -> str:
    return '"' + _str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def n(v) -> str:
    s = to_fixed(_plus(v), 6).rstrip("0")
    if s.endswith("."): s = s[:-1]
    return "0" if s == "-0" or s == "" else s


def mm(v) -> str:
    return n(_plus(v) / 1000)


# ---- the parsed document, with what the DOM gives that xml.etree doesn't: each element's parent and its prefixes ----

class _El(ET.Element):
    "an element that knows its parent and the namespace prefixes in scope, as a DOM element does"


class _Builder(ET.TreeBuilder):
    def __init__(self):
        super().__init__(element_factory=_El)
        self._scopes = [{"xml": XMLNS}]
        self._pending = {}
        self._stack = []

    def start_ns(self, prefix, uri):
        self._pending[prefix] = uri

    def start(self, tag, attrs):
        e = super().start(tag, attrs)
        scope = self._scopes[-1]
        if self._pending: scope = {**scope, **self._pending}
        self._pending = {}
        self._scopes.append(scope)
        e.ns = scope
        e.parent = self._stack[-1] if self._stack else None
        self._stack.append(e)
        return e

    def end(self, tag):
        self._scopes.pop()
        self._stack.pop()
        return super().end(tag)


def _local(e) -> str:
    t = e.tag
    return t.split("}", 1)[1] if t.startswith("{") else t


def _get_ns(e, ns, k):
    "getAttributeNS"
    return e.get("{%s}%s" % (ns, k)) if ns else e.get(k)


def _get(e, qname):
    "getAttribute, by the qualified name as the file writes it"
    if ":" not in qname: return e.get(qname)
    prefix, k = qname.split(":", 1)
    uri = getattr(e, "ns", {}).get(prefix)
    return e.get("{%s}%s" % (uri, k)) if uri else None


def _children(e) -> list:
    return list(e)


def _descendants(e) -> list:
    "getElementsByTagName('*') / querySelectorAll('*'): every element under e, in document order"
    it = e.iter()
    next(it)
    return list(it)


def _select_all(e, name) -> list:
    "querySelectorAll(name) for a type selector"
    return [c for c in _descendants(e) if _local(c) == name]


def _select(e, name):
    for c in e.iter():
        if c is not e and _local(c) == name: return c
    return None


def _prev(e):
    "previousElementSibling"
    p = getattr(e, "parent", None)
    if p is None: return None
    sib = list(p)
    for i, c in enumerate(sib):
        if c is e: return sib[i - 1] if i > 0 else None
    return None


def _text(e) -> str:
    "textContent"
    return "".join(e.itertext())


def wb(e, k):
    v = _get_ns(e, NS, k)
    return v if truthy(v) else _get(e, "wb:" + k)


def num(e, k, d=None) -> float:
    v = e.get(k)
    return (0 if d is None else d) if v is None or v == "" else to_number(v)


def ancestor(e, kind):
    p = getattr(e, "parent", None)
    while p is not None:
        if wb(p, "kind") == kind: return p
        p = getattr(p, "parent", None)
    return None


def title_of(e) -> str:
    t = next((c for c in _children(e) if _local(c) == "title"), None)
    return _text(t) if t is not None else ""


_DIE_T = _jre(r"translate\(\s*([-\d.e]+)[\s,]+([-\d.e]+)\s*\)\s*(?:rotate\(\s*([-\d.e]+)\s*\))?\s*scale\(\s*1[\s,]+-1\s*\)")


# translate(x y) [rotate(a)] scale(1 -1), as the spec allows for a die group.
def die_transform(s) -> Obj:
    m = _DIE_T.search(_str(s or ""))
    if not m: raise ValueError("A die group has a transform this can't read: " + _str(s))
    return obj(tx=to_number(m[1]), ty=to_number(m[2]), rot=-to_number(m[3]) if m[3] else 0)


_ROT = _jre(r"rotate\(\s*([-\d.e]+)")


# A land turned by an angle that isn't a quarter turn carries rotate(a cx cy).
def rotate_of(s):
    m = _ROT.search(_str(s or ""))
    return -to_number(m[1]) if m else 0


_TOK = _jre(r"[MLHVZmlhvz]|-?\d*\.?\d+(?:e[-+]?\d+)?")
_LETTER = _jre(r"[A-Za-z]")


# Path data of straight segments, as lists of points; each M starts a new one.
def subpaths(d) -> list:
    out, toks = [], _TOK.findall(_str(d))
    tok = lambda j: toks[j] if j < len(toks) else None
    cur, x, y, cmd, i = None, 0, 0, "M", 0
    while i < len(toks):
        if _LETTER.search(toks[i]):
            cmd = toks[i]; i += 1
            if cmd == "Z" or cmd == "z":
                if cur is not None: cur.closed = True
                continue
        rel, C = cmd == cmd.lower(), cmd.upper()
        if C == "M" or C == "L":
            a, b = to_number(tok(i)), to_number(tok(i + 1)); i += 2
            x = x + a if rel else a; y = y + b if rel else b
        elif C == "H":
            a = to_number(tok(i)); i += 1
            x = x + a if rel else a
        elif C == "V":
            b = to_number(tok(i)); i += 1
            y = y + b if rel else b
        else:
            i += 1
            continue
        if C == "M":
            cur = obj(pts=[x, y], closed=False); out.append(cur)
            cmd = "L" if cmd == "M" else "l"
        elif cur is not None: cur.pts.extend([x, y])
    return out


def shape_of(e):
    k = _local(e)
    if k == "circle": return obj(kind="circle", x=num(e, "cx"), y=num(e, "cy"), r=num(e, "r"))
    if k == "rect": return obj(kind="rect", x=num(e, "x"), y=num(e, "y"), w=num(e, "width"), h=num(e, "height"))
    if k == "path":
        P = [v for s in subpaths(e.get("d")) for v in s.pts]
        X, Y = P[0::2], P[1::2]
        return obj(kind="rect", x=_jmin(*X), y=_jmin(*Y), w=_jmax(*X) - _jmin(*X), h=_jmax(*Y) - _jmin(*Y), path=True)
    if k == "g":
        parts = [shape_of(c) for c in _children(e) if _local(c) in ("circle", "rect", "path", "g")]
        box = [[s.x - s.r, s.y - s.r, s.x + s.r, s.y + s.r] if s.kind == "circle" else [s.x, s.y, s.x + s.w, s.y + s.h] for s in parts]
        x0, y0 = _jmin(*[b[0] for b in box]), _jmin(*[b[1] for b in box])
        x1, y1 = _jmax(*[b[2] for b in box]), _jmax(*[b[3] for b in box])
        return obj(kind="rect", x=x0, y=y0, w=x1 - x0, h=y1 - y0, path=True)
    return None


_HEX = _jre(r"^#(..)(..)(..)$")


def _hex(v) -> str:
    "Number.prototype.toString(16), for an integer or NaN"
    if isinstance(v, float) and math.isnan(v): return "NaN"
    return format(int(v), "x")


# The stroke colours were darkened for white paper (see export.js), so this lightens them back.
def lighten(hex):
    m = _HEX.search(_str(hex or ""))
    if not m: return None
    return "#" + "".join(_hex(_jmin(255, js_round(parse_int(v, 16) / 0.72))).rjust(2, "0") for v in (m[1], m[2], m[3]))


# ---- reading ----

_LAYER_NAME = _jre(r"^(F|B|In\d+)\.(Cu|SilkS)$|^Edge\.Cuts$")
MARK = _jre(r"^(.+)\.F(\d+)'*$")
_MARK_CLASS = _jre(r"\bmark\b")
_PADDLE_CLASS = _jre(r"\bpaddle\b")
_MARK_TITLE = _jre(r"^(\S+):")
_PART_VALUE = _jre(r"^[^:]+: ([^,]+)")
_PADDLE_TITLE = _jre(r"^Die paddle \S* (\S+)")
_ASSUMED = _jre(r"assumed")
_DIE_NAME = _jre(r"^[^:]+: (.+?), [\d.]+ × [\d.]+ mm")
_ARTWORK = _jre(r" artwork$")
_DATA_URI = _jre(r"^data:image\/[a-z]+;base64,")
_DATUM = _jre(r"^[BC]$")
_JS_SPACES = _jre(r"\s+")


def _match1(rx, s):
    "(s.match(rx) || [])[1]"
    m = rx.search(s)
    return m[1] if m else None


def _read(text):
    "the document's root element, as DOMParser gives it, or the error it gives for a file that isn't well-formed"
    try:
        p = ET.XMLParser(target=_Builder())
        p.feed(_str(text))
        root = p.close()
    except ET.ParseError:
        root = None
    if root is None or any(_local(e) == "parsererror" for e in root.iter()):
        raise ValueError("This file isn't well-formed SVG, so it can't be read.")
    return root


def parse(text) -> Obj:
    root = _read(text)
    all_ = _descendants(root)
    kinds = lambda k: [e for e in all_ if wb(e, "kind") == k]
    if not kinds("die"): raise ValueError("This SVG has no wirebond.svg die in it (no wb:kind=\"die\"), so there's nothing to open.")
    out = obj(design=wb(root, "design") or "", notes=[], rules=obj())
    # The seal (seal.js): was the file changed after it was written? Writing it again from here seals it afresh, so say so now.
    out.seal = seal.check(root)
    if out.seal == "data changed": out.notes.append("Its seal doesn't match: the data was changed after the file was written, by hand or in another program. Check it before you trust it.")
    if out.seal == "drawing changed": out.notes.append("Its seal shows the drawing was changed after the file was written, but not its data: its labels, hover text or colours may not match.")
    for k, key in (("rule-wire-gap", "gap"), ("rule-edge-clear", "edge")):
        if truthy(wb(root, k)): out.rules[key] = _plus(wb(root, k))

    # The board: its outline and, if there is one, the board view the app writes, with the picture in it.
    outline = next((e for e in kinds("outline") if ancestor(e, "die") is None), None)
    out.outline = obj(x=num(outline, "x"), y=num(outline, "y"), w=num(outline, "width"), h=num(outline, "height"),
                      name=wb(outline, "name") or "board") if outline is not None else None
    views = kinds("board")
    view = views[0] if views else None
    out.picture = obj()
    if view is not None:
        for g in _select_all(view, "g"):
            name = _get(g, "inkscape:label") or _get_ns(g, INKSCAPE, "label")
            if not _LAYER_NAME.search(name or ""): continue
            L = out.picture[name] = obj(fills=[], strokes=[], circles=[], texts=[])
            for e in _children(g):
                k = _local(e)
                if k == "path":
                    w, fill = num(e, "stroke-width", 0), e.get("class") == "f"
                    for s in subpaths(e.get("d")): (L.fills if fill else L.strokes).append(obj(pts=s.pts, closed=s.closed, w=w))
                elif k == "circle": L.circles.append([num(e, "cx"), num(e, "cy"), num(e, "r")])
                elif k == "text":
                    size, r = num(e, "font-size", 1000), rotate_of(e.get("transform"))
                    L.texts.append(obj(s=_text(e), x=num(e, "x"), y=num(e, "y") - size * 0.35, size=size, rot=r))
    # The substrate's copper marks, in the bond diagram: a fiducial named like one (U102.F1), or the copper the app draws for
    # a mark that isn't used. They go back into their footprint as copper, in the order written, so they come back with
    # the same names, and their roles go with them. Any other fiducial is the board's own, kept as a footprint below.

    def is_mark(e):
        if ancestor(e, "die") is not None or ancestor(e, "board") is not None: return False
        if wb(e, "kind") == "fiducial": return bool(MARK.search(wb(e, "name") or ""))
        return not truthy(wb(e, "kind")) and bool(_MARK_CLASS.search(e.get("class") or ""))

    marks = []
    for e in all_:
        if not is_mark(e): continue
        name = wb(e, "name") if truthy(wb(e, "kind")) else _match1(_MARK_TITLE, title_of(e)) or ""
        ref = _match1(MARK, name)
        k = _local(e)
        if k == "circle": geo = obj(circle=[num(e, "cx"), num(e, "cy"), num(e, "r")])
        elif k == "path":
            sp = subpaths(e.get("d"))
            geo = obj(pts=sp[0].pts if sp else None)
        else: geo = obj()
        marks.append(obj(name=name, ref=ref, role=(wb(e, "role") or "align") if truthy(wb(e, "kind")) else "off",
                         datum=wb(e, "datum") or None, **geo))
    out.marks = [m for m in marks if truthy(m.ref) and (truthy(m.circle) or (truthy(m.pts) and len(m.pts) >= 6))]
    fids = [obj(name=wb(e, "name"), role=wb(e, "role") or "align", datum=wb(e, "datum") or None, shape=shape_of(e))
            for e in kinds("fiducial") if ancestor(e, "die") is None and not is_mark(e)]
    out.fids = [f for f in fids if f.shape is not None]
    if any(ancestor(e, "die") is not None for e in kinds("fiducial")): out.notes.append("Eye points drawn inside a die aren't kept: the bench has no place for them yet.")
    out.parts = [obj(name=wb(e, "name"), height=_plus(wb(e, "height")) if truthy(_plus(wb(e, "height"))) else None,
                     value=_match1(_PART_VALUE, title_of(e)) or "", box=shape_of(e)) for e in kinds("part")]

    # Lands, and the paddle the app draws under the die, which has no wb:kind but places a die when there's nothing else.
    lands = []
    for e in kinds("land"):
        name = wb(e, "name") or ""
        dot = name.rfind(".")
        w, h, rx = num(e, "width"), num(e, "height"), num(e, "rx", 0)
        s = _jmin(w, h)
        shape = ("circle" if abs(w - h) < 1e-6 else "oval") if rx >= s / 2 - 1e-6 and rx > 0 else "roundrect" if rx > 0 else "rect"
        lands.append(obj(name=name, ref=name[:dot] if dot > 0 else "L", num=name[dot + 1:] if dot > 0 else name, net=wb(e, "net") or None,
                         x=num(e, "x") + w / 2, y=num(e, "y") + h / 2, w=w, h=h, rot=rotate_of(e.get("transform")),
                         shape=shape, rr=rx / s if rx > 0 else 0))
    out.lands = lands
    pad = next((e for e in all_ if _local(e) == "rect" and _PADDLE_CLASS.search(e.get("class") or "")), None)
    out.paddle = obj(x=num(pad, "x") + num(pad, "width") / 2, y=num(pad, "y") + num(pad, "height") / 2, w=num(pad, "width"),
                     h=num(pad, "height"), rot=rotate_of(pad.get("transform")),
                     num=_match1(_PADDLE_TITLE, title_of(pad)) or "") if pad is not None else None

    # The stack: each die's thickness and attach, the board's thickness and a glob top.
    layers = [obj(name=wb(e, "name") or "", role=wb(e, "role") or "", material=wb(e, "material") or None,
                  z=-(num(e, "y") + num(e, "height")), t=num(e, "height")) for e in kinds("layer")]
    find = lambda f: next((l for l in layers if f(l)), None)
    sub = find(lambda l: l.role == "substrate")
    # A thickness the file marks as assumed stays unstated, so it reads as assumed again.
    sub_el = next((e for e in kinds("layer") if wb(e, "role") == "substrate"), None)
    out.boardThick = sub.t if sub is not None and not _ASSUMED.search(title_of(sub_el)) else None
    mold = find(lambda l: l.role == "mold")
    out.glob = mold.z + mold.t if mold is not None else None

    # Dies: placement, outline, pads, the picture of the artwork and their height.
    die_groups = kinds("die")
    # A placement tolerance is read from its indicator's attributes alone; what the indicator draws is for people.
    tols = kinds("tolerance")
    dies = []
    for g in die_groups:
        id = wb(g, "name") or "D1"
        T = die_transform(g.get("transform"))
        o = next((c for c in _children(g) if wb(c, "kind") == "outline"), None)
        if o is None: raise ValueError(f'Die {id} has no outline (wb:kind="outline"), so its size is unknown.')
        name = _match1(_DIE_NAME, title_of(o)) or id
        pads = [obj(num=wb(e, "name"), net=wb(e, "net") or None, x=num(e, "x"), y=num(e, "y"), w=num(e, "width"), h=num(e, "height"))
                for e in _descendants(g) if wb(e, "kind") == "pad"]
        # Its artwork: an image inside the group, or the app's own, in a group titled "<name> artwork" just before it.
        img = _select(g, "image")
        prev = _prev(g)
        if img is None and prev is not None and _ARTWORK.search(title_of(prev)): img = _select(prev, "image")
        href = (img.get("href") or _get_ns(img, XLINK, "href")) if img is not None else None
        art = href[href.find(",") + 1:] if truthy(href) and _DATA_URI.search(href) else None
        die = find(lambda l: l.role == "die" and l.name == id) or (find(lambda l: l.role == "die") if len(die_groups) == 1 else None)
        att = find(lambda l: l.role == "attach" and l.name == id + " attach") or (find(lambda l: l.role == "attach") if len(die_groups) == 1 else None)
        tl = next((e for e in tols if wb(e, "applies-to") == id), None)
        tol = (_plus(wb(tl, "tol")) if truthy(_plus(wb(tl, "tol"))) else 0) if tl is not None and wb(tl, "char") == "position" else 0
        if tl is not None and not truthy(tol): out.notes.append(f"{id}'s placement tolerance isn't a position tolerance with a diameter, so it isn't kept.")
        dies.append(obj(id=id, name=name, w=num(o, "width"), h=num(o, "height"), tx=T.tx, ty=T.ty, rot=T.rot, pads=pads, art=art, tol=tol,
                        cell=wb(g, "gds-cell") or None, padLayer=wb(g, "pad-layer") or None,
                        thick=die.t if die is not None else None, bottom=die.z if die is not None else None,
                        attach=(att.t if att is not None else 0) if die is not None else None))
    out.dies = dies
    # A die whose underside isn't on its attach on the board sits on another die, or at a height of its own.
    for d in out.dies:
        if d.bottom is None: continue
        base = d.bottom - (d.attach if truthy(d.attach) else 0)
        if base < 0.5: continue
        under = next((o for o in out.dies if o is not d and o.bottom is not None and abs(o.bottom + o.thick - base) < 0.5), None)
        if under is not None: d.on = under.id
        else: d.on = "custom"; d.customUm = d.bottom

    profiles = []
    for e in kinds("profile"):
        choice = wb(e, "choice")
        if truthy(choice):
            profiles.append(obj(name=wb(e, "name"), choice=choice))
            continue
        pl = next((c for c in _children(e) if _local(c) == "polyline"), None)
        profiles.append(obj(name=wb(e, "name"), material=wb(e, "material") or "Au", d=_plus(pl.get("stroke-width")) if pl is not None else 25,
                            style=wb(e, "style") or "ball-wedge", dir=wb(e, "dir") or "forward", moves=wb(e, "moves") or "180/0",
                            interp="polyline" if wb(e, "interp") == "polyline" else "spline",
                            colour=lighten(pl.get("stroke")) if pl is not None else None))
    out.profiles = profiles
    out.wires = [obj(name=wb(e, "name"), **{"from": wb(e, "from") or ""}, to=wb(e, "to") or "", toKind=wb(e, "to-kind") or None,
                     profile=wb(e, "profile") or None, seq=_plus(wb(e, "seq")) if truthy(_plus(wb(e, "seq"))) else None,
                     net=wb(e, "net") or None, x1=num(e, "x1"), y1=num(e, "y1"), x2=num(e, "x2"), y2=num(e, "y2"),
                     d=num(e, "stroke-width", 25)) for e in kinds("wire")]
    for i, w in enumerate(out.wires):
        if not truthy(w.seq): w.seq = i + 1
    return out


# ---- writing it as a board ----

LAYERS = [[0, "F.Cu", "signal"], [2, "B.Cu", "signal"], [9, "F.Adhes", "user", "F.Adhesive"], [11, "B.Adhes", "user", "B.Adhesive"], [13, "F.Paste", "user"], [15, "B.Paste", "user"], [5, "F.SilkS", "user", "F.Silkscreen"], [7, "B.SilkS", "user", "B.Silkscreen"], [1, "F.Mask", "user"], [3, "B.Mask", "user"], [17, "Dwgs.User", "user", "User.Drawings"], [19, "Cmts.User", "user", "User.Comments"], [25, "Edge.Cuts", "user"], [31, "F.CrtYd", "user", "F.Courtyard"], [29, "B.CrtYd", "user", "B.Courtyard"], [35, "F.Fab", "user"], [33, "B.Fab", "user"], [55, "User.9", "user", "Wirebond"]]
BARE = "(attr board_only exclude_from_pos_files exclude_from_bom allow_missing_courtyard)"


def xy(x, y) -> str:
    return f"(xy {mm(x)} {mm(y)})"


def stroke(w) -> str:
    return f"(stroke (width {mm(w)}) (type solid))"


def hidden(k, v) -> str:
    return f'\t\t(property {q(k)} {q(v)} (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 0.1 0.1) (thickness 0.01))))'


def rot(x, y, a):
    r = a * math.pi / 180
    c, s = math.cos(r), math.sin(r)
    return [x * c + y * s, -x * s + y * c]


def _at(a, i):
    "a[i] of a list of numbers, or NaN past the end, as undefined makes it"
    return a[i] if 0 <= i < len(a) else NAN


def to_kicad(m) -> str:
    o = ["(kicad_pcb", "\t(version 20260206)", f"\t(generator {q(BRAND.generator)})", '\t(generator_version "10.0")',
         "\t(general\n" + (f"\t\t(thickness {n(m.boardThick / 1000)})\n" if truthy(m.boardThick) else "") + "\t\t(legacy_teardrops no)\n\t)", '\t(paper "A4")',
         "\t(layers\n" + "\n".join(f"\t\t({r[0]} {q(r[1])} {r[2]}{' ' + q(r[3]) if len(r) > 3 and truthy(r[3]) else ''})" for r in LAYERS) + "\n\t)", "\t(setup\n\t\t(pad_to_mask_clearance 0)\n\t)",
         '\t(property "wb_source" "opened from a .wb.svg: a picture of the board, its copper has no nets")']
    if truthy(m.design): o.append(f'\t(property "wb_design" {q(m.design)})')
    if truthy(m.picture) and truthy(m.picture.get("F.Cu")): o.append('\t(property "wb_picture" "yes")')
    # A file written from a lone footprint has no board, and its numbers start at the crop's corner: keep it that way.
    if not truthy(m.outline) and not (truthy(m.picture) and truthy(m.picture.get("Edge.Cuts"))): o.append('\t(property "wb_board" "none")')

    # The lands, one footprint per reference, at the origin so the pads carry board positions. The paddle joins the biggest.
    refs, marks = {}, {}
    for l in m.lands: refs.setdefault(l.ref, []).append(l)
    for k in m.marks or []:
        marks.setdefault(k.ref, []).append(k)
        refs.setdefault(k.ref, [])
    order = sorted(refs, key=lambda r: -len(refs[r]))
    biggest = order[0] if order else None
    for ref, ls in refs.items():
        o.append(f'\t(footprint {q("wbsvg_substrate:" + _str(ref))}\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n\t\t(property "Reference" {q(ref)} (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 0.5 0.5) (thickness 0.08))))')
        # Its copper marks: the role of each as a field, and the mark itself as filled copper, in the order the file has them.
        ms = marks.get(ref) or []
        for k in ms: o.append(hidden("wb_fiducial_" + _str(k.name), k.role))
        for k in ms:
            if truthy(k.datum) and _DATUM.search(_str(k.datum)): o.append(hidden("wb_datum_" + _str(k.name), k.datum))
        o.append("\t\t(attr smd)")
        for k in ms:
            if truthy(k.circle):
                c = k.circle
                o.append(f'\t\t(fp_circle (center {mm(c[0])} {mm(c[1])}) (end {mm(c[0] + c[2])} {mm(c[1])}) (stroke (width 0) (type solid)) (fill yes) (layer "F.Cu"))')
            else: o.append(f'\t\t(fp_poly (pts {chunk(k.pts)}) (stroke (width 0) (type solid)) (fill yes) (layer "F.Cu"))')
        for l in ls:
            shape = "oval" if l.shape == "oval" else l.shape
            o.append(f'\t\t(pad {q(l.num)} smd {_str(shape)} (at {mm(l.x)} {mm(l.y)}{" " + n(l.rot) if truthy(l.rot) else ""}) (size {mm(l.w)} {mm(l.h)})'
                     f'{f" (roundrect_rratio {n(l.rr)})" if shape == "roundrect" else ""} (layers "F.Cu" "F.Mask"){f" (net {q(l.net)})" if truthy(l.net) else ""})')
        if truthy(m.paddle) and ref == biggest:
            P = m.paddle
            o.append(f'\t\t(pad {q(P.num)} smd rect (at {mm(P.x)} {mm(P.y)}{" " + n(P.rot) if truthy(P.rot) else ""}) (size {mm(P.w)} {mm(P.h)}) (layers "F.Cu" "F.Mask"))')
        o.append("\t)")

    # Dies, as mechanical footprints: an outline and each pad as a filled Fab rectangle with "number net" over it.
    for d in m.dies:
        W_, H_ = d.w / 1000, d.h / 1000
        x0, y1 = -W_ / 2, H_ / 2
        ax, ay = rot(x0, y1, d.rot)
        px, py = d.tx / 1000 - ax, d.ty / 1000 - ay
        o.extend([f'\t(footprint {q("wbsvg_die:" + _str(d.name))}\n\t\t(layer "F.Cu")\n\t\t(at {n(px)} {n(py)}{" " + n(d.rot) if truthy(d.rot) else ""})',
                  f'\t\t(property "Reference" {q(d.id)} (at 0 {n(-H_ / 2 - 0.3)} 0) (layer "F.Fab") (effects (font (size 0.3 0.3) (thickness 0.05))))',
                  f'\t\t(property "Value" {q(d.name)} (at 0 {n(H_ / 2 + 0.3)} 0) (layer "F.Fab") (effects (font (size 0.3 0.3) (thickness 0.05))))',
                  hidden("wb_kind", "die")])
        if d.thick is not None: o.append(hidden("wb_thickness_um", n(d.thick)))
        if truthy(d.tol): o.append(hidden("wb_position_tol_um", n(d.tol)))
        if d.attach is not None: o.append(hidden("wb_attach_um", n(d.attach)))
        if truthy(d.on):
            o.append(hidden("wb_sits_on", d.on))
            if d.on == "custom": o.append(hidden("wb_bottom_um", n(d.customUm)))
        o.extend([f"\t\t{BARE}", f'\t\t(fp_rect (start {n(x0)} {n(-H_ / 2)}) (end {n(-x0)} {n(y1)}) (stroke (width 0.02) (type solid)) (fill no) (layer "F.Fab"))'])
        for p in d.pads:
            cx, cy, w, h = (p.x + p.w / 2) / 1000 + x0, y1 - (p.y + p.h / 2) / 1000, p.w / 1000, p.h / 1000
            size = _jmax(0.01, _jmin(w, h) * 0.22)
            label = _str(p.num) + (" " + _JS_SPACES.sub("_", _str(p.net)) if truthy(p.net) else "")
            o.extend([f'\t\t(fp_rect (start {n(cx - w / 2)} {n(cy - h / 2)}) (end {n(cx + w / 2)} {n(cy + h / 2)}) (stroke (width 0.001) (type solid)) (fill yes) (layer "F.Fab"))',
                      f'\t\t(fp_text user {q(label)} (at {n(cx)} {n(cy)}) (layer "F.Fab") (effects (font (size {n(size)} {n(size)}) (thickness {n(size / 8)}))))'])
        o.append("\t)")

    # Wires, as the board form: each says its ends and profile, and draws its run on the Wirebond layer.
    for w in m.wires:
        o.extend([f'\t(footprint "wbsvg_wire"\n\t\t(layer "F.Cu")\n\t\t(at {mm(w.x1)} {mm(w.y1)})', hidden("Reference", w.name if truthy(w.name) else "W" + _str(w.seq)),
                  hidden("wb_kind", "wire"), hidden("wb_from", w["from"]), hidden("wb_to", w.to)])
        if truthy(w.toKind): o.append(hidden("wb_to_kind", w.toKind))
        if truthy(w.profile): o.append(hidden("wb_type", w.profile))
        o.append(hidden("wb_seq", _str(w.seq)))
        if truthy(w.net): o.append(hidden("wb_net", w.net))
        o.extend([f"\t\t{BARE}", f'\t\t(fp_line (start 0 0) (end {mm(w.x2 - w.x1)} {mm(w.y2 - w.y1)}) {stroke(w.d if truthy(w.d) else 25)} (layer "User.9"))', "\t)"])

    # Fiducials and parts, as the footprints the bench recognises when it writes the board view again.
    for f in m.fids:
        s = f.shape
        circle = s.kind == "circle"
        cx, cy = (s.x, s.y) if circle else (s.x + s.w / 2, s.y + s.h / 2)
        pad = f'(pad "" smd circle (at 0 0) (size {mm(2 * s.r)} {mm(2 * s.r)})' if circle else f'(pad "" smd rect (at 0 0) (size {mm(s.w)} {mm(s.h)})'
        o.extend([f'\t(footprint "wbsvg:fiducial"\n\t\t(layer "F.Cu")\n\t\t(at {mm(cx)} {mm(cy)})', f'\t\t(property "Reference" {q(f.name)} (at 0 -1 0) (layer "F.Fab") (hide yes) (effects (font (size 0.5 0.5) (thickness 0.08))))',
                  hidden("wb_kind", "fiducial"), hidden("wb_role", f.role)])
        if truthy(f.datum): o.append(hidden("wb_datum", f.datum))
        o.extend([f"\t\t{BARE}", f'\t\t{pad} (layers "F.Cu" "F.Mask"){" (property pad_prop_fiducial_glob)" if f.role == "align" else ""})', "\t)"])
    for p in m.parts:
        b = p.box
        cx, cy = b.x + b.w / 2, b.y + b.h / 2
        o.extend([f'\t(footprint "wbsvg:part"\n\t\t(layer "F.Cu")\n\t\t(at {mm(cx)} {mm(cy)})', f'\t\t(property "Reference" {q(p.name)} (at 0 0 0) (layer "F.Fab") (effects (font (size 0.3 0.3) (thickness 0.05))))',
                  f'\t\t(property "Value" {q(p.value if truthy(p.value) else p.name)} (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 0.3 0.3) (thickness 0.05))))', hidden("wb_kind", "part")])
        if truthy(p.height): o.append(hidden("wb_height_um", n(p.height)))
        o.extend(["\t\t(attr smd)", f'\t\t(fp_rect (start {mm(-b.w / 2)} {mm(-b.h / 2)}) (end {mm(b.w / 2)} {mm(b.h / 2)}) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))', "\t)"])

    # The picture, on its own layers. Without one, the outline alone becomes the board edge.
    pic = m.picture if truthy(m.picture) else {}
    for layer, L in pic.items():
        for f in L.fills: o.append(f"\t(gr_poly (pts {chunk(f.pts)}) (stroke (width 0) (type solid)) (fill yes) (layer {q(layer)}))")
        for s in L.strokes:
            if truthy(s.closed): o.append(f"\t(gr_poly (pts {chunk(s.pts)}) {stroke(s.w)} (fill no) (layer {q(layer)}))")
            else:
                P = s.pts
                for i in range(2, len(P), 2):
                    o.append(f"\t(gr_line (start {mm(P[i - 2])} {mm(P[i - 1])}) (end {mm(P[i])} {mm(_at(P, i + 1))}) {stroke(s.w)} (layer {q(layer)}))")
        for x, y, r in L.circles: o.append(f"\t(gr_circle (center {mm(x)} {mm(y)}) (end {mm(x + r)} {mm(y)}) (stroke (width 0) (type solid)) (fill yes) (layer {q(layer)}))")
        for t in L.texts:
            o.append(f"\t(gr_text {q(t.s)} (at {mm(t.x)} {mm(t.y)}{' ' + n(t.rot) if truthy(t.rot) else ''}) (layer {q(layer)}) (effects (font (size {mm(t.size)} {mm(t.size)}) (thickness {mm(t.size / 7)}))))")
    if not truthy(pic.get("Edge.Cuts")) and truthy(m.outline):
        b = m.outline
        o.append(f'\t(gr_rect (start {mm(b.x)} {mm(b.y)}) (end {mm(b.x + b.w)} {mm(b.y + b.h)}) (stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts"))')
    o.extend(["\t(embedded_fonts no)", ")"])
    return "\n".join(o) + "\n"


def chunk(pts) -> str:
    return " ".join(xy(pts[i], _at(pts, i + 1)) for i in range(0, len(pts), 2))


_LOOKS = _jre(r"""xmlns:wb\s*=\s*["']urn:wbsvg:""")


def _head16(s: str, units: int) -> str:
    "s.slice(0, units), counting UTF-16 code units as JavaScript does"
    count = 0
    for i, c in enumerate(s):
        count += 2 if ord(c) > 0xFFFF else 1
        if count > units: return s[:i]
    return s


# Does this text look like a wirebond.svg, before anything is changed?
def looks(text) -> bool:
    return bool(_LOOKS.search(_head16(_str(text), 4000)))
